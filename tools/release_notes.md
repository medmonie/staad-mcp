## Install (no Python, no build)

1. Quit Claude Desktop completely (tray icon > Quit): the installer replaces the server exe it runs.
2. Download **StaadMcp.zip** below, unzip it and double-click **install.bat** as yourself (not *Run as administrator*).
   It installs the server (one exe) in `%LOCALAPPDATA%\StaadMcp\staad\` and adds `staad` to Claude Desktop, Codex,
   Gemini CLI and Google Antigravity when they are installed, keeping your other servers; each settings file is
   backed up first.
3. Open STAAD.Pro (licensed; tested on STAAD.Pro 2025, 25.0.0.539) with a model, start the client and ask
   *"Check the STAAD model status."*

Run STAAD.Pro and the client at the same privilege level (both normal). Uninstall: `uninstall.bat` from the same zip.
Full guide: [README](https://github.com/medmonie/staad-mcp#readme); actions and parameters: `ACTIONS.md` in the zip.

## 0.8.1 (8 December 2026)

- Fixes from two code audits of 0.8.0 (`docs/AUDIT_0_8_0.md`, `docs/AUDIT_2_REVIEW.md`): `apply_std_commands`
  holds its allowlist on every command of a line, input-file edits never leave a `UNIT` line in force, nothing
  changes the model while an analysis runs, fuller `plate_forces` summaries, `export_report` and `capture_view`
  fixes, and more (see `CHANGELOG.md`).
- Gemini CLI and Google Antigravity as clients (`staad_read` and `staad_edit`, as for Codex).
- Tested: offline suite 237 tests; full live regression on STAAD.Pro 2025, 329 checks, 0 failed.

The server reads and edits the model and runs STAAD.Pro's own analysis and design. It makes no design decisions:
codes, load combinations and parameters are always the engineer's.
