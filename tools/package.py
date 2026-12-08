"""Make the package from the server build (run by build_package.bat), as the CSI MCP's package_editions.py does.

    package.py <built exe>      e.g. build\\bin\\staad-mcp-server.exe

dist\\StaadMcp\\ with staad-mcp-server.exe, install.bat / uninstall.bat, INSTALL.txt, ACTIONS.md, README.md,
CHANGELOG.md, LICENSE.md; then dist\\StaadMcp.zip and dist\\StaadMcp-source.zip.
"""
import shutil
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "server"))
import catalog  # noqa: E402
from safety import staged_file  # noqa: E402

SOURCE = (".gitignore", "README.md", "CHANGELOG.md", "LICENSE.md", "ROADMAP.md", "build_package.bat",
          "setup_server.bat", "publish_to_github.bat", "publish_release.bat", "migrate_layout.bat", "package/*.bat", "package/INSTALL.txt",
          "server/*.py", "server/requirements.txt", "server/requirements.lock", "tools/*.py", "tools/*.ps1", "tools/release_notes.md", "docs/*.md",
          "tests/*.py", "tests/data/*", "live_test/*.py", "live_test/*.bat", "live_test/*.std",
          "live_test/benchmarks.md")


def source_archive(dist: Path) -> None:
    with staged_file(dist / "StaadMcp-source.zip", overwrite=True) as tmp:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as archive:
            for pattern in SOURCE:
                for path in sorted(ROOT.glob(pattern)):
                    if path.is_file() and not path.is_symlink():
                        archive.write(path, "staad-mcp/" + path.relative_to(ROOT).as_posix())


def main(built: str) -> int:
    exe = Path(built)
    if not exe.is_file():
        print("built exe not found:", exe)
        return 1
    dist = ROOT / "dist"
    out = dist / "StaadMcp"
    out.mkdir(parents=True, exist_ok=True)
    with staged_file(out / "staad-mcp-server.exe", overwrite=True) as tmp:
        shutil.copy2(exe, tmp)
    for f in ("install.bat", "uninstall.bat"):
        shutil.copy2(ROOT / "package" / f, out / f)
    for f in ("README.md", "CHANGELOG.md", "LICENSE.md"):
        shutil.copy2(ROOT / f, out / f)
    shutil.copy2(ROOT / "docs" / "ACTIONS.md", out / "ACTIONS.md")
    text = (ROOT / "package" / "INSTALL.txt").read_text(encoding="utf-8").replace("{VERSION}", catalog.SERVER_VERSION)
    (out / "INSTALL.txt").write_text(text, encoding="utf-8")
    with staged_file(dist / "StaadMcp.zip", overwrite=True) as tmp:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as archive:
            for path in sorted(out.iterdir()):
                archive.write(path, "StaadMcp/" + path.name)
    source_archive(dist)
    print("dist\\StaadMcp.zip and dist\\StaadMcp-source.zip written")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else ""))
