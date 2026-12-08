"""Shared helpers for the phase live tests: logging, tool calls, checks, benchmarks.md."""

from __future__ import annotations

import asyncio
import glob
import json
import os
import re
import sys
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "server"))

import tools_impl as server                       # noqa: E402

WORK_DIR = os.path.join(HERE, "work")
BENCH = os.path.join(HERE, "benchmarks.md")


class Run:
    def __init__(self, name: str):
        self.log_path = os.path.join(HERE, f"{name}_log.txt")
        self.passed: list[str] = []
        self.failed: list[str] = []
        self.bench_rows: list[str] = []
        self.deviations: list[str] = []
        if os.path.exists(self.log_path):
            os.remove(self.log_path)

    def log(self, text: str = "") -> None:
        with open(self.log_path, "a", encoding="utf-8") as handle:
            handle.write(text + "\n")

    def tool(self, tool_name: str, /, **kwargs) -> dict:
        started = time.perf_counter()
        self.log(f"\n--> {tool_name}({', '.join(f'{k}={v!r}' for k, v in kwargs.items())})")
        try:
            out = asyncio.run(getattr(server, tool_name)(**kwargs))
        except Exception:                        # noqa: BLE001
            out = {"status": "python_exception", "traceback": traceback.format_exc()}
        text = json.dumps(out, indent=1, default=str)
        self.log(f"[{time.perf_counter() - started:.2f} s] " +
                 (text if len(text) < 4000 else text[:4000] + "\n... (truncated)"))
        return out

    def check(self, label: str, ok: bool, detail: str = "") -> bool:
        (self.passed if ok else self.failed).append(label)
        self.log(f"{'PASS' if ok else 'FAIL'}  {label}  {detail}")
        return ok

    def bench(self, label: str, expected: float, got: float | None, tol: float,
              known_deviation: str | None = None) -> None:
        """Compare with a hand value. ``known_deviation`` explains an expected miss (for
        example mesh discretisation): the row is reported, but not counted as a failure."""
        if got is not None and known_deviation:
            diff = abs(got - expected) / max(abs(expected), 1e-12)
            ok = diff <= tol
            outcome = "PASS" if ok else "DEVIATION"
            (self.passed if ok else self.deviations).append(label)
            self.log(f"{'PASS' if ok else 'DEVN'}  {label}  expected {expected:.5g}, STAAD "
                     f"{got:.5g}, diff {diff:.3%} ({known_deviation})")
            self.bench_rows.append(f"| {label} | {expected:.5g} | {got:.5g} | {diff:.3%} | "
                                   f"{tol:.0%} | {outcome}{'' if ok else ': ' + known_deviation} |")
            return
        if got is None:
            self.check(label, False, "no value")
            self.bench_rows.append(f"| {label} | {expected:.5g} | - | - | {tol:.0%} | FAIL |")
            return
        diff = abs(got - expected) / max(abs(expected), 1e-12)
        ok = diff <= tol
        self.check(label, ok, f"expected {expected:.5g}, STAAD {got:.5g}, diff {diff:.3%}")
        self.bench_rows.append(f"| {label} | {expected:.5g} | {got:.5g} | {diff:.3%} | "
                               f"{tol:.0%} | {'PASS' if ok else 'FAIL'} |")

    def finish(self, title: str) -> int:
        self.log(f"\nRESULT: {len(self.passed)} passed, {len(self.failed)} failed, "
                 f"{len(self.deviations)} documented deviations")
        for name in self.deviations:
            self.log(f"  deviation: {name}")
        for name in self.failed:
            self.log(f"  failed: {name}")
        self.log(f"{title} FINISHED")
        return 0 if not self.failed else 1


def write_bench_section(key: str, heading: str, intro: str, rows: list[str]) -> None:
    """Replace one phase's section of benchmarks.md, keeping the other phases."""
    body = (f"<!-- {key} -->\n## {heading}\n\n{intro}\n\n"
            "| Check | Hand | STAAD.Pro | Difference | Tolerance | Result |\n"
            "|---|---|---|---|---|---|\n" + "\n".join(rows) + f"\n<!-- /{key} -->\n")
    text = ""
    if os.path.exists(BENCH):
        with open(BENCH, encoding="utf-8") as handle:
            text = handle.read()
    if not text.startswith("# Live benchmarks"):
        text = "# Live benchmarks\n\n"
    pattern = re.compile(rf"<!-- {key} -->.*?<!-- /{key} -->\n?", re.S)
    if pattern.search(text):
        text = pattern.sub(lambda _: body, text)
    else:
        legacy = re.compile(rf"## {re.escape(heading.split(':')[0])}.*?(?=\n## |\Z)", re.S)
        text = legacy.sub("", text).rstrip() + "\n\n" + body
    with open(BENCH, "w", encoding="utf-8") as handle:
        handle.write(text)


def clean_work_folder(prefixes: tuple[str, ...]) -> None:
    """Keep only the latest run per benchmark (files STAAD.Pro holds open are skipped)."""
    for prefix in prefixes:
        runs = sorted({os.path.splitext(p)[0] for p in glob.glob(os.path.join(WORK_DIR, prefix + "*"))
                       if os.path.splitext(p)[0][-15:].replace("_", "").isdigit()})
        for stem in runs[:-1]:
            for path in glob.glob(stem + ".*") + glob.glob(stem + "_*"):
                try:
                    os.remove(path)
                except OSError:
                    pass


def latest(prefix: str) -> str | None:
    files = glob.glob(os.path.join(WORK_DIR, prefix + "*.std"))
    files = [f for f in files if os.path.splitext(f)[0][-15:].replace("_", "").isdigit()]
    return max(files, key=os.path.getmtime) if files else None


def in_work(path: str) -> bool:
    return bool(path) and os.path.normcase(os.path.dirname(os.path.abspath(path))) == \
        os.path.normcase(WORK_DIR)
