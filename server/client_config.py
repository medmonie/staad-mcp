"""Add or remove the "staad" server in the MCP clients on this PC (install.bat). Taken from the CSI MCP.

    staad-mcp-server.exe --configure-clients <path of the installed exe>
    server.py --configure-clients        entry for this python + server.py
    server.py --remove-clients

Configuring also removes the old "staad-pro" entry (0.5.x and earlier, 34 separate tools), which "staad" replaces.

Done in Python rather than PowerShell: company Group Policy often blocks PowerShell scripts. Every file is backed up,
merged (other servers such as civil3d and revit, and other settings, are kept), written, then read back to confirm.
Exit code 0 when every client found was handled.

Claude Desktop: %APPDATA%\\Claude\\claude_desktop_config.json, for the Microsoft Store (MSIX) app also
%LOCALAPPDATA%\\Packages\\Claude_*\\LocalCache\\Roaming\\Claude\\claude_desktop_config.json, and for Claude Desktop 6.x
%LOCALAPPDATA%\\Claude-Data\\claude_*\\claude_desktop_config.json (the one 6.x reads; it holds other settings too, which
are kept). Codex: ~/.codex/config.toml. Gemini CLI: ~/.gemini/settings.json ($GEMINI_CLI_HOME/.gemini when set).
Google Antigravity: ~/.gemini/config/mcp_config.json (2.x: the app, the IDE and the CLI share it) and
~/.gemini/antigravity/mcp_config.json (1.x). Codex, Gemini CLI and Antigravity get STAAD_MCP_SPLIT=1 (staad_read and
staad_edit, so reading can be allowed without allowing changes); Claude Desktop gets the single `staad` tool.
"""
from __future__ import annotations

import json
import os
import shutil
import uuid
from pathlib import Path
from typing import Any

import tomlkit
from tomlkit.exceptions import TOMLKitError
from safety import staged_file
from windows_lock import exclusive

LEGACY = "staad-pro"     # the 34-tool server of 0.5.x and earlier


def name() -> str:
    return "staad"


def _env(name: str) -> Path | None:
    value = os.environ.get(name)
    return Path(value) if value else None


def claude_files() -> list[Path]:
    appdata, local = _env("APPDATA"), _env("LOCALAPPDATA")
    files: list[Path] = []
    packages = sorted((local / "Packages").glob("Claude_*")) if local and (local / "Packages").is_dir() else []
    installed = bool(packages) or bool(local and (local / "AnthropicClaude").is_dir())
    if appdata and ((appdata / "Claude").is_dir() or installed):
        files.append(appdata / "Claude" / "claude_desktop_config.json")
    for package in packages:
        store = package / "LocalCache" / "Roaming" / "Claude"
        if store.is_dir():
            files.append(store / "claude_desktop_config.json")
    # Claude Desktop 6.x (Store app) reads %LOCALAPPDATA%\Claude-Data\claude_<publisher id>\claude_desktop_config.json;
    # the two files above are no longer read by it (found 26 Nov 2026: entries there were ignored).
    data = local / "Claude-Data" if local else None
    if data and data.is_dir():
        files += [d / "claude_desktop_config.json" for d in sorted(data.glob("claude_*"))
                  if (d / "claude_desktop_config.json").is_file()]
    return files


def gemini_files() -> list[tuple[str, Path]]:
    """Settings files of the Google clients installed for this user: (client name, file).

    Gemini CLI: settings.json when it exists or `gemini` is on PATH. Antigravity 2.x: config/mcp_config.json when
    the config folder exists. Antigravity 1.x: antigravity/mcp_config.json when that file exists, or when its
    folder exists and there is no 2.x config folder (2.x keeps other data in the antigravity folder, so the folder
    alone does not mean 1.x is in use; no file is created there for a client that would not read it)."""
    home = _env("USERPROFILE") or Path.home()
    found: list[tuple[str, Path]] = []
    seen: set[Path] = set()

    def add(label: str, path: Path) -> None:
        resolved = path.resolve()
        if resolved not in seen:
            seen.add(resolved)
            found.append((label, path))

    settings = (_env("GEMINI_CLI_HOME") or home) / ".gemini" / "settings.json"
    if settings.is_file() or shutil.which("gemini") is not None:
        add("Gemini CLI", settings)
    root = home / ".gemini"
    shared, legacy = root / "config", root / "antigravity"
    if shared.is_dir():
        add("Antigravity", shared / "mcp_config.json")
    if (legacy / "mcp_config.json").is_file() or (legacy.is_dir() and not shared.is_dir()):
        add("Antigravity 1.x", legacy / "mcp_config.json")
    return found


KEEP_BACKUPS = 5     # newest backups kept per settings file (each install / uninstall adds one)


def _backup(path: Path) -> None:
    if not path.exists():
        return
    path.with_name(path.name + ".bak-" + uuid.uuid4().hex).write_bytes(path.read_bytes())
    try:
        old = sorted(path.parent.glob(path.name + ".bak-*"), key=lambda f: f.stat().st_mtime)[:-KEEP_BACKUPS]
        for f in old:
            if f.is_file() and not f.is_symlink():
                f.unlink()
    except OSError:
        pass                # tidying up must never stop an install


def _json_client(path: Path, entry: dict[str, Any] | None, *, split: bool = False) -> str:
    """Merge the entry into (or with entry None remove it from) a {"mcpServers": {...}} settings file. split adds
    env.STAAD_MCP_SPLIT = "1" unless the user's entry already sets it."""
    if entry is None and not path.exists():
        return f"no {name()} entry"
    text = path.read_text(encoding="utf-8-sig") if path.exists() else ""
    try:
        config = json.loads(text) if text.strip() else {}
    except ValueError as exc:
        raise RuntimeError(f"not valid JSON ({exc}); fix it or add the entry by hand") from None
    if not isinstance(config, dict):
        raise RuntimeError("the file is not a JSON object; add the entry by hand")
    servers = config.get("mcpServers", {})
    if not isinstance(servers, dict):
        raise RuntimeError('"mcpServers" is not an object; add the entry by hand')
    key = name()
    legacy = key != LEGACY and entry is not None and LEGACY in servers
    if entry is None:
        if key not in servers:
            return f"no {key} entry"
        _backup(path)
        del servers[key]
    else:
        previous = servers.get(key, {})
        if not isinstance(previous, dict):
            raise RuntimeError("Existing MCP entry is not an object")
        updated = {**previous, **entry}
        if "args" not in entry:
            updated.pop("args", None)
        if split:
            prev_env = previous.get("env")
            if prev_env is not None and not isinstance(prev_env, dict):
                raise RuntimeError('Existing MCP entry "env" is not an object')
            entry_env = entry.get("env")
            if entry_env is not None and not isinstance(entry_env, dict):
                raise RuntimeError('MCP entry "env" is not an object')
            merged_env = {**(prev_env or {}), **(entry_env or {})}
            merged_env.setdefault("STAAD_MCP_SPLIT", "1")
            updated["env"] = merged_env
        if updated == previous and not legacy:
            return "already configured"
        _backup(path)
        servers[key] = updated
        if legacy:
            del servers[LEGACY]
    config["mcpServers"] = servers
    path.parent.mkdir(parents=True, exist_ok=True)
    with staged_file(path, overwrite=True) as tmp:
        tmp.write_text(json.dumps(config, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    check = json.loads(path.read_text(encoding="utf-8")).get("mcpServers", {})
    if check != servers:
        raise RuntimeError("written but not found when read back")
    return "removed" if entry is None else ("configured (old staad-pro entry removed)" if legacy else "configured")


def _claude(path: Path, entry: dict[str, Any] | None) -> str:
    return _json_client(path, entry, split=False)


def _gemini(path: Path, entry: dict[str, Any] | None) -> str:
    return _json_client(path, entry, split=True)


def codex_lines(entry: dict[str, Any], key: str | None = None) -> list[str]:
    key = key or name()
    lines = [f"[mcp_servers.{key}]", "command = " + json.dumps(entry["command"])]
    if entry.get("args"):
        lines.append("args = [" + ", ".join(json.dumps(a) for a in entry["args"]) + "]")
    lines += ["", f"[mcp_servers.{key}.env]", 'STAAD_MCP_SPLIT = "1"']
    return lines


def _codex(path: Path, entry: dict[str, Any] | None) -> str:
    key = name()
    original = path.read_text(encoding="utf-8-sig")
    try:
        doc = tomlkit.parse(original)
    except TOMLKitError as exc:
        raise RuntimeError(f"not valid TOML ({exc}); fix it or add the entry by hand") from None
    servers = doc.setdefault("mcp_servers", tomlkit.table())
    if not isinstance(servers, dict):
        raise RuntimeError('"mcp_servers" is not a TOML table; add the entry by hand')
    if entry is None:
        if key not in servers:
            return f"no {key} entry"
        del servers[key]
        if not servers:
            del doc["mcp_servers"]
    else:
        target = servers.setdefault(key, tomlkit.table())
        if not isinstance(target, dict):
            raise RuntimeError(f'Existing "mcp_servers.{key}" entry is not a TOML table')
        target["command"] = entry["command"]
        if entry.get("args"):
            target["args"] = entry["args"]
        else:
            target.pop("args", None)
        env = target.setdefault("env", tomlkit.table())
        if not isinstance(env, dict):
            raise RuntimeError(f'Existing "mcp_servers.{key}.env" entry is not a TOML table')
        env.setdefault("STAAD_MCP_SPLIT", "1")
        if key != LEGACY:
            servers.pop(LEGACY, None)
    revised = tomlkit.dumps(doc)
    if revised == original:
        return "already configured"
    if tomlkit.parse(revised).unwrap() != doc.unwrap():
        raise RuntimeError("TOML round-trip validation failed")
    _backup(path)
    with staged_file(path, overwrite=True) as tmp:
        tmp.write_text(revised, encoding="utf-8")
    return "removed" if entry is None else "configured"


def run(entry: dict[str, Any] | None) -> int:
    """entry: {"command": ..., "args"?: [...]} to add, or None to remove. Prints one line per client."""
    failed = 0
    files = claude_files()
    if not files:
        print("Claude Desktop: not installed for this user (no Claude folder or app found)")
    for path in files:
        try:
            with exclusive("client-config"):
                print(f"Claude Desktop: {_claude(path, entry)}: {path}")
        except Exception as exc:  # noqa: BLE001 - report every client, then fail at the end
            failed += 1
            print(f"Claude Desktop: FAILED: {path}: {exc}")
    codex = (_env("CODEX_HOME") or ((_env("USERPROFILE") or Path.home()) / ".codex")) / "config.toml"
    if codex.exists():
        try:
            with exclusive("client-config"):
                print(f"Codex: {_codex(codex, entry)}: {codex}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"Codex: FAILED: {codex}: {exc}")
    google = gemini_files()
    if not google:
        print("Gemini CLI / Antigravity: not installed for this user (no settings file or folder found)")
    for label, path in google:
        try:
            with exclusive("client-config"):
                print(f"{label}: {_gemini(path, entry)}: {path}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"{label}: FAILED: {path}: {exc}")
    if failed:
        sample = entry or {"command": "<path of the installed server exe>"}
        print("Add the entry by hand, inside \"mcpServers\": Claude Desktop > Settings > Developer > Edit Config; "
              "Gemini CLI: ~/.gemini/settings.json; Antigravity: ~/.gemini/config/mcp_config.json: "
              + json.dumps({name(): sample}))
    return 1 if failed else 0
