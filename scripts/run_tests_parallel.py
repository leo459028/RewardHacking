"""The full pytest suite in several processes at once (v1.6.6), for the release gate.

Usage:
    python scripts/run_tests_parallel.py                 # every test file under tests/, up to 6 processes
    python scripts/run_tests_parallel.py --processes 4

The same tests with the same options as ``pytest -q -W error::DeprecationWarning``. The files are divided into parts and
each part runs in its own pytest process. The run fails when a part fails, a test fails, or a collected test has no
result. CI still runs the suite in one process, which also covers the order of the files.
"""

from __future__ import annotations

import argparse
import io
import os
import re
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MAX_PROCESSES = 6
PARTS_PER_PROCESS = 3  # small parts, so that one slow file does not leave the other processes idle
TIMEOUT_SECONDS = 1700  # below the gate's own limit for this step, so that no test process outlives it
OPTIONS = ("-q", "-W", "error::DeprecationWarning", "-p", "no:cacheprovider")


@dataclass
class Results:
    passed: int = 0
    skipped: int = 0
    failed: int = 0
    per_file: Counter = field(default_factory=Counter)
    failures: list[str] = field(default_factory=list)


def default_processes(cpus: int | None) -> int:
    return max(1, min(MAX_PROCESSES, (cpus or 1) // 2))


def divide(sizes: dict[str, int], parts: int) -> list[list[str]]:
    """Every file in exactly one part; the largest files first, each to the part with the least so far."""
    count = max(1, min(parts, len(sizes)))
    result: list[list[str]] = [[] for _ in range(count)]
    load = [0] * count
    for name in sorted(sizes, key=lambda item: (-sizes[item], item)):
        index = load.index(min(load))
        result[index].append(name)
        load[index] += sizes[name]
    return [sorted(part) for part in result]


def file_of(classname: str, files: set[str]) -> str:
    """``tests.test_a.TestB`` -> ``tests/test_a.py``; empty when no such file is part of the run."""
    names = classname.split(".")
    candidates = ("/".join(names[:length]) + ".py" for length in range(len(names), 0, -1))
    return next((name for name in candidates if name in files), "")


def read_report(xml_text: str, files: set[str], results: Results) -> None:
    for case in ET.fromstring(xml_text).iter("testcase"):
        classname, tags = case.get("classname") or "", {child.tag for child in case}
        # A file that cannot be collected has an empty class name and its module as the name.
        name = file_of(classname or case.get("name") or "", files)
        results.per_file[name] += 1
        if tags & {"failure", "error"}:
            results.failed += 1
            results.failures.append(f"{classname}::{case.get('name')}")
        elif "skipped" in tags:
            results.skipped += 1
        else:
            results.passed += 1


def collected_per_file(output: str) -> Counter:
    return Counter(match.group(1) for match in re.finditer(r"^(tests/.+?\.py)::", output, re.M))


def problems(codes: list[int], expected: Counter, results: Results, files: Iterable[str] = ()) -> list[str]:
    found = [f"part {number} ended with exit code {code}" for number, code in enumerate(codes, 1) if code != 0]
    found += [f"failed: {name}" for name in results.failures]
    found += [
        f"{name}: {results.per_file[name]} results for {count} collected tests"
        for name, count in sorted(expected.items())
        if results.per_file[name] < count
    ]
    found += [f"{name}: no collected test and no result" for name in sorted(files) if not expected[name] and not results.per_file[name]]
    return found if expected else [*found, "no tests were collected"]


def summary_line(results: Results, seconds: float) -> str:
    """In the form of pytest's last line, which ``release_gate.py`` reads."""
    failed = f"{results.failed} failed, " if results.failed else ""
    return f"{failed}{results.passed} passed, {results.skipped} skipped in {seconds:.2f}s"


def run_part(number: int, files: list[str], reports: Path, deadline: float) -> tuple[int, str]:
    command = [sys.executable, "-m", "pytest", *OPTIONS, f"--junitxml={reports / f'{number}.xml'}", *files]
    try:
        done = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=max(1.0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        return 124, "timed out"
    return done.returncode, done.stdout + done.stderr


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--processes", type=int, default=default_processes(os.cpu_count()))
    processes = max(1, parser.parse_args(argv).processes)
    started = time.monotonic()
    collect = subprocess.run([sys.executable, "-m", "pytest", *OPTIONS, "--collect-only", "tests"], cwd=ROOT,
                             capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
    if collect.returncode != 0:
        print(collect.stdout[-3000:] + collect.stderr[-3000:])
        return 1
    sizes = {path.relative_to(ROOT).as_posix(): path.stat().st_size for path in (ROOT / "tests").rglob("test_*.py")}
    parts = divide(sizes, processes * PARTS_PER_PROCESS)
    print(f"{len(sizes)} test files in {len(parts)} parts, {processes} processes", flush=True)
    results, codes = Results(), []
    with tempfile.TemporaryDirectory(prefix="rh-tests-") as folder, ThreadPoolExecutor(processes) as pool:
        reports = Path(folder)
        deadline = started + TIMEOUT_SECONDS
        runs = [pool.submit(run_part, number, files, reports, deadline) for number, files in enumerate(parts, 1)]
        for number, run in enumerate(runs, 1):
            code, output = run.result()
            codes.append(code)
            if code != 0:
                print(f"--- part {number}, exit code {code}\n{output[-6000:]}", flush=True)
            report = reports / f"{number}.xml"
            if report.is_file():
                read_report(report.read_text(encoding="utf-8"), set(sizes), results)
    found = problems(codes, collected_per_file(collect.stdout), results, sizes)
    for line in found[:40]:
        print(f"[FAIL] {line}")
    print(summary_line(results, time.monotonic() - started))
    return 1 if found else 0


if __name__ == "__main__":
    if isinstance(sys.stdout, io.TextIOWrapper):  # a console code page cannot print every test output; the gate reads UTF-8
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(main())
