"""Edit safety and output policy (same as the CSI, Revit and Civil 3D MCP servers): output folder, table
export, change log, model snapshots.

Output folder: STAAD_MCP_OUTPUT, else %USERPROFILE%\\Documents\\StaadMcp
    exports\\        full tables written when a result is cut to max_rows (or when asked)
    change_log.jsonl one line per edit action that ran (not dry runs)
Snapshots go next to the model: <model folder>\\_staad_mcp_snapshots\\<model>_<yyyymmdd-hhmmss>[_label].std
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import re
import shutil
import tempfile
import zipfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any

log = logging.getLogger("staad_mcp.safety")

MAX_LOG_LINE = 64_000    # characters of one change_log.jsonl line


def output_root() -> Path:
    root = Path(os.environ.get("STAAD_MCP_OUTPUT") or (Path.home() / "Documents" / "StaadMcp"))
    root.mkdir(parents=True, exist_ok=True)
    return root


def stamp() -> str:
    return dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")


@contextmanager
def staged_file(target: Path, overwrite: bool = False):
    """Publish a completed sibling file without truncating an existing destination on failure."""
    fd, filename = tempfile.mkstemp(dir=target.parent, suffix=target.suffix)
    os.close(fd)
    tmp = Path(filename)
    try:
        yield tmp
        if overwrite:
            os.replace(tmp, target)
        elif os.name == "nt":
            os.rename(tmp, target)  # Windows refuses an existing destination atomically.
        else:
            os.link(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


def safe_stem(text: str, limit: int = 60) -> str:
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", text.strip()).strip("._") or "table"
    return stem[:limit]


def check_input_file(path: Path) -> None:
    if path.stat().st_size > 64 * 1024 * 1024:
        raise ValueError("Input exceeds the 64 MiB file limit.")
    if path.suffix.lower() in (".xlsx", ".xlsm"):
        with zipfile.ZipFile(path) as book:
            if sum(entry.file_size for entry in book.infolist()) > 128 * 1024 * 1024:
                raise ValueError("Workbook exceeds the 128 MiB uncompressed limit.")


def _csv_text(value):
    """Prefix text Excel would run as a formula; numbers kept as text (e.g. '-1.5', '+3') stay as they are."""
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        try:
            float(value)
            return value
        except ValueError:
            return "'" + value
    return value


def literal_cells(workbook):
    for sheet in workbook:
        for row in sheet.iter_rows():
            for cell in row:
                if cell.data_type == "f":
                    cell.data_type = "s"


def export_frame(df: Any, stem: str, fmt: str, folder: Path | None = None, auto: bool = False) -> Path:
    """Write a DataFrame as CSV (UTF-8 with BOM, opens cleanly in Excel), XLSX (openpyxl) or JSON records.
    auto: nobody asked for this file (an answer was cut to max_rows): it is named ..._auto_<time> and removed again
    after STAAD_MCP_KEEP_EXPORT_DAYS (prune_exports)."""
    own = folder is None
    folder = folder or (output_root() / "exports")
    folder.mkdir(parents=True, exist_ok=True)
    if own:
        prune_exports(folder)
    path = folder / f"{safe_stem(stem)}{'_auto' if auto else ''}_{stamp()}.{fmt}"
    with staged_file(path) as tmp:
        if fmt == "csv":
            df.map(_csv_text).rename(columns=_csv_text).to_csv(tmp, index=False, encoding="utf-8-sig")
        elif fmt == "xlsx":
            import pandas as pd
            if len(df) > 1_048_575:
                raise ValueError(f"{len(df)} rows do not fit one Excel sheet (1,048,575); use export csv.")
            with pd.ExcelWriter(tmp, engine="openpyxl") as writer:
                df.to_excel(writer, index=False, sheet_name=safe_stem(stem, 31))
                literal_cells(writer.book)
        elif fmt == "json":
            df.to_json(tmp, orient="records", indent=1, force_ascii=False, double_precision=15)
        else:
            raise ValueError("Unknown export format.")
    return path


# --------------------------------------------------------------------------- retention (audit 5 Dec, L13)
# What the server writes by itself must not grow without limit. Only files it named itself are ever removed:
#   change_log.jsonl      rotated at MAX_LOG_BYTES to change_log.1.jsonl ... .5.jsonl (the oldest is dropped)
#   exports\               the AUTOMATIC table exports (written because an answer was cut to max_rows; named
#                         <table>_auto_<time>.csv) older than STAAD_MCP_KEEP_EXPORT_DAYS (default 30; 0 = keep
#                         all); an export that was asked for (export: csv / xlsx / json,
#                         export_tables_to_excel) stays
#   _staad_mcp_snapshots\   the newest STAAD_MCP_KEEP_SNAPSHOTS copies per model are kept (default 20; 0 = keep all)
# Reports and files written to an output_path the user gave are never touched.
MAX_LOG_BYTES = 10 << 20
LOG_GENERATIONS = 5
_AUTO_EXPORT = re.compile(r"_auto_\d{8}-\d{6}-\d{6}(?:_\d+)?\.(?:csv|json|xlsx)$")
_last_pruned_exports: dict[Path, float] = {}
_PRUNE_INTERVAL_SECONDS = 86_400.0


def _keep(name: str, default: int) -> int:
    try:
        return max(0, int(os.environ.get(name, default)))
    except ValueError:
        return default


def _rotate_log(path: Path) -> None:
    if not path.is_file() or path.stat().st_size < MAX_LOG_BYTES:
        return
    for n in range(LOG_GENERATIONS, 0, -1):
        older = path.with_name(f"{path.stem}.{n}{path.suffix}")
        newer = path if n == 1 else path.with_name(f"{path.stem}.{n - 1}{path.suffix}")
        if newer.is_file():
            os.replace(newer, older)


def prune_exports(folder: Path) -> int:
    """Remove this server's automatic exports older than the limit; at most once per day per folder.
    Returns files removed."""
    days = _keep("STAAD_MCP_KEEP_EXPORT_DAYS", 30)
    if not days:
        return 0
    key = folder.resolve()
    now = dt.datetime.now().timestamp()
    last = _last_pruned_exports.get(key)
    if last is not None and (now - last) < _PRUNE_INTERVAL_SECONDS:
        return 0
    _last_pruned_exports[key] = now
    limit, removed = now - days * 86400, 0
    try:
        for f in folder.iterdir():
            if f.is_file() and not f.is_symlink() and _AUTO_EXPORT.search(f.name) and f.stat().st_mtime < limit:
                try:
                    f.unlink()
                    removed += 1
                except OSError:
                    continue          # open in Excel: left for the next start
    except OSError as exc:
        log.warning("exports not pruned: %s", exc)
    if removed:
        log.info("removed %d automatic exports older than %d days from %s", removed, days, folder)
    return removed


def prune_snapshots(folder: Path, stem: str, suffix: str) -> list[str]:
    """Keep the newest snapshots of one model; returns the names removed (oldest first)."""
    keep = _keep("STAAD_MCP_KEEP_SNAPSHOTS", 20)
    if not keep:
        return []
    own = re.compile(re.escape(stem) + r"_(\d{8}-\d{6}-\d{6})(?:_[A-Za-z0-9._-]{1,40})?" + re.escape(suffix) + "$", re.I)
    # oldest first by the time in the name: the copies carry the model file's own modification time
    files = sorted((f for f in folder.iterdir() if f.is_file() and not f.is_symlink() and own.fullmatch(f.name)),
                   key=lambda f: own.fullmatch(f.name).group(1))
    removed = []
    for f in files[:-keep]:
        try:
            f.unlink()
            removed.append(f.name)
        except OSError:
            continue
    return removed


def log_change(entry: dict[str, Any]) -> None:
    """Append one JSON line to the change log; never raises (logging must not break an edit)."""
    try:
        line = {"time": dt.datetime.now().isoformat(timespec="seconds"), **entry}
        text = json.dumps(line, ensure_ascii=False, default=str)
        if len(text) > MAX_LOG_LINE:      # e.g. 20 000 table rows: keep the entry, shorten its two big parts
            for part in ("params", "outcome"):
                as_text = json.dumps(line.get(part), ensure_ascii=False, default=str)
                if len(as_text) > MAX_LOG_LINE // 4:
                    line[part] = {"shortened": True, "characters": len(as_text), "start": as_text[:MAX_LOG_LINE // 4]}
            text = json.dumps(line, ensure_ascii=False, default=str)
        path = output_root() / "change_log.jsonl"
        _rotate_log(path)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(text + "\n")
    except Exception as exc:  # noqa: BLE001
        log.warning("change log not written: %s", exc)


def snapshot_file(model_path: str, label: str = "") -> dict[str, Any]:
    """Copy the model file as last saved on disk. The open program is not touched (no Save As)."""
    src = Path(model_path)
    if not src.is_file():
        raise FileNotFoundError(f"model file not found on disk: {src}")
    folder = src.parent / "_staad_mcp_snapshots"
    folder.mkdir(exist_ok=True)
    name = f"{src.stem}_{stamp()}" + (f"_{safe_stem(label, 40)}" if label else "") + src.suffix
    dest = folder / name
    with staged_file(dest) as tmp:
        shutil.copy2(src, tmp)
    saved = dt.datetime.fromtimestamp(src.stat().st_mtime).isoformat(timespec="seconds")
    out = {"snapshot": str(dest), "model_file": str(src), "model_last_saved": saved,
           "note": "The snapshot is the model as last saved; changes not yet saved in STAAD.Pro are not in it."}
    try:
        dropped = prune_snapshots(folder, src.stem, src.suffix)
    except OSError as exc:
        log.warning("old snapshots not pruned: %s", exc)
        dropped = []
    if dropped:
        out["older_snapshots_removed"] = len(dropped)
    return out


