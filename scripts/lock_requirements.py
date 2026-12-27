"""Generate and check the hash-pinned dependency lists (v1.6.7 D18, D19, D33).

Usage:
    python scripts/lock_requirements.py --check     # offline: Stage 1, CI and the release gate
    python scripts/lock_requirements.py --verify    # --check, then compare hashes and dependencies with PyPI
    python scripts/lock_requirements.py --python <path>             # same conditions again (after an input changed)
    python scripts/lock_requirements.py --python <path> --update    # move the cut-off time to 14 days ago
    python scripts/lock_requirements.py --python <path> --security "name==1.2.3" --advisory GHSA-xxxx-xxxx-xxxx

``requirements*.txt`` hold the ranges and are the inputs. One shared resolution (``shared.txt``) fixes one version per
package; every group list is a subset of it. The sandbox guest image is resolved on its own. The conditions and the
SHA-256 of every input and output are in ``requirements/lock/manifest.json``.

``--check`` reads files only: it never resolves again, because a release yanked later would change the result of an
unchanged pull request. ``--verify`` accepts yanked releases for the same reason. Neither replaces the audit and the
review of a changed list: another real release inside the ranges passes both, and so does a package that its parent
only needs for an extra or a platform that is not used. Generating needs the exact ``uv``
version below and an installed Python named by its path: nothing is ever downloaded to run it.
"""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from packaging.markers import Marker
from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

ROOT = Path(__file__).resolve().parents[1]
LOCK_DIR = "requirements/lock"
MANIFEST = f"{LOCK_DIR}/manifest.json"
SHARED = f"{LOCK_DIR}/shared.txt"
GUEST = "docker/sandbox-python/requirements.lock"
MIN_AGE = timedelta(days=14)
CUTOFF_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

_CPYTHON = "platform_python_implementation == 'CPython' and implementation_name == 'cpython'"
# Everything that decides a resolution, apart from the cut-off time and the security exceptions. A change here needs
# new lists: --check compares these values with the manifest.
SETTINGS = {
    "schema": 1,
    "tool": {"name": "uv", "version": "0.13.13"},
    "index": "https://pypi.org/simple",
    "python": "3.11",  # lowest supported version; the lists hold for every later one
    "environments": [  # each package needs a wheel in both
        f"sys_platform == 'linux' and platform_machine == 'x86_64' and {_CPYTHON}",
        f"sys_platform == 'win32' and platform_machine == 'AMD64' and {_CPYTHON}",
    ],
    "targets": [  # each list must be installable from wheels alone here
        {"platform": "x86_64-pc-windows-msvc", "python": "3.11"},
        {"platform": "x86_64-unknown-linux-gnu", "python": "3.12"},
    ],
}

_DEV, _RUNTIME = "requirements-dev.txt", "requirements.txt"
_OTEL, _SANDBOX = "requirements-otel.txt", "requirements-sandbox.txt"
_CORPUS, _AUDIT, _E2E = "requirements-corpus.txt", f"{LOCK_DIR}/inputs/audit.in", f"{LOCK_DIR}/inputs/e2e.in"
# Output -> (purpose, inputs). SHARED comes first: every other list except GUEST is constrained by it.
LISTS: dict[str, tuple[str, tuple[str, ...]]] = {
    SHARED: ("Shared versions of every group", (_DEV, _OTEL, _SANDBOX, _CORPUS, _AUDIT, _E2E)),
    f"{LOCK_DIR}/image.txt": ("Application image without OpenTelemetry", (_RUNTIME, _SANDBOX)),
    f"{LOCK_DIR}/image-otel.txt": ("Application image with OpenTelemetry", (_RUNTIME, _SANDBOX, _OTEL)),
    f"{LOCK_DIR}/migrations.txt": ("Migration checks", (_RUNTIME,)),
    f"{LOCK_DIR}/ci-test.txt": ("Tests in CI and local development", (_DEV, _OTEL)),
    f"{LOCK_DIR}/sandbox-host.txt": ("Host side of the sandbox checks", (_DEV, _SANDBOX)),
    f"{LOCK_DIR}/audit.txt": ("Dependency audit tool", (_AUDIT,)),
    f"{LOCK_DIR}/e2e.txt": ("Browser E2E tool", (_E2E,)),
    f"{LOCK_DIR}/corpus.txt": ("Corpus conversion", (_CORPUS,)),
    GUEST: ("Sandbox guest image", ("docker/sandbox-python/requirements.txt",)),
}
EXCEPTION_FIELDS = ("package", "version", "advisory", "date")
ADVISORY_RE = re.compile(r"GHSA(-[23456789cfghjmpqrvwx]{4}){3}|CVE-[0-9]{4}-[0-9]{4,}|PYSEC-[0-9]{4}-[0-9]+")
_NAME = r"[a-z0-9]+(?:-[a-z0-9]+)*"
_VERSION = r"[0-9][0-9a-z.!]*"  # no local part: the index does not take such releases
_PYTHON = r"python_(?:full_)?version (?:<|<=|>|>=) '3\.[0-9]+(?:\.[0-9]+)?'"
_PLATFORM = r"sys_platform == '(?:linux|win32)'"
_PIN_RE = re.compile(rf"({_NAME})==({_VERSION})(?: ; ({_PYTHON}|{_PLATFORM}|{_PYTHON} and {_PLATFORM}))? \\")
_HASH_RE = re.compile(r"    --hash=sha256:([0-9a-f]{64})( \\)?")
_VIA_RE = re.compile(rf"    # via ((?:-r [\w./-]+|{_NAME})(?:, (?:-r [\w./-]+|{_NAME}))*)", re.ASCII)
_INPUT_NAME_RE = re.compile(r"[A-Za-z0-9]+(?:[-_][A-Za-z0-9]+)*")
_NO_SOLUTION = "No solution found"


class LockError(Exception):
    """Generating or verifying cannot continue; nothing was written."""


class NoSolution(LockError):
    """The resolver answered that no set of versions fits, as opposed to failing for another reason."""


@dataclass(frozen=True)
class Pin:
    name: str
    version: str
    marker: str
    hashes: tuple[str, ...]
    via: tuple[str, ...]


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def input_files() -> list[str]:
    """Every input, including the files that another input includes with ``-r``."""
    return sorted({name for _, sources in LISTS.values() for name in sources} | {_RUNTIME})


# --- reading ---------------------------------------------------------------------------------------------------------


def read_text(root: Path, name: str) -> tuple[str, list[str]]:
    """An input or a list, and a problem for everything that could make pip read it differently from this script.

    pip honours a byte order mark and an encoding named in a comment, and ends lines at more characters than LF. Only
    printable ASCII and LF are allowed, so there is one way to read the file.
    """
    data = (root / name).read_bytes()
    problems = []
    for number, line in enumerate(data.split(b"\n"), 1):
        if re.search(rb"[^\x20-\x7e]", line):
            problems.append(f"line {number}: only printable ASCII characters and LF are allowed")
        elif re.search(rb"#.*coding[:=]", line, re.IGNORECASE):
            problems.append(f"line {number}: a comment must not name an encoding")
    return data.decode("ascii", errors="replace"), problems


def header_lines(output: str) -> list[str]:
    installed_as = "requirements.lock" if output == GUEST else output
    return [
        f"# {LISTS[output][0]}. Generated by scripts/lock_requirements.py: do not edit.",
        f"# Install with: python -m pip install --require-hashes --only-binary=:all: -r {installed_as}",
    ]


def parse_list(output: str, text: str) -> tuple[dict[str, Pin], list[str]]:
    """Pins by name, and a problem for every line that is not exactly what ``format_list`` writes.

    A list is the two header lines, then for each package its pin, its hashes and one "via" note. Nothing else is
    accepted: no URL, path, option, range or other comment.
    """
    pins: dict[str, Pin] = {}
    problems: list[str] = []
    *lines, rest = text.split("\n")
    if rest:
        problems.append("the last line has no line end")
    if lines[:2] != header_lines(output):
        problems.append("line 1: the first two lines are not the generated header")
    index = 2
    while index < len(lines):
        start = index
        match = _PIN_RE.fullmatch(lines[index])
        index += 1
        hashes: list[str] = []
        more = True
        while match and more and index < len(lines) and (item := _HASH_RE.fullmatch(lines[index])):
            hashes.append(item[1])
            more = bool(item[2])
            index += 1
        note = _VIA_RE.fullmatch(lines[index]) if match and not more and index < len(lines) else None
        if match is None or not _is_version(match[2]):
            problems.append(f"line {start + 1}: not an exact release from the index: {lines[start][:80]}")
        elif note is None:
            problems.append(f"line {start + 1}: {match[1]} needs SHA-256 hashes, one note and nothing else")
        elif match[1] in pins:
            problems.append(f"line {start + 1}: {match[1]} is listed twice")
        else:
            pins[match[1]] = Pin(match[1], match[2], match[3] or "", tuple(hashes), tuple(note[1].split(", ")))
        if note is not None:
            index += 1
        else:
            while index < len(lines) and lines[index].startswith(" "):  # the rest of the entry reported above
                index += 1
    sources = {f"-r {name}" for name in (*LISTS[output][1], _RUNTIME)}
    for pin in pins.values():
        problems += [
            f"{pin.name} names an unknown source: {parent}"
            for parent in pin.via
            if parent not in sources and parent not in pins
        ]
    return pins, problems


def _is_version(value: str) -> bool:
    try:
        Version(value)
    except InvalidVersion:
        return False
    return re.fullmatch(_VERSION, value) is not None


def load_list(root: Path, output: str) -> tuple[dict[str, Pin], list[str]]:
    text, problems = read_text(root, output)
    pins, found = parse_list(output, text)
    return pins, problems + found


def direct_requirements(
    root: Path, source: str, chain: tuple[str, ...] = ()
) -> tuple[list[tuple[str, Requirement]], list[str]]:
    """The ranges of one input and of the inputs it includes, each with the file that holds it."""
    text, found_problems = read_text(root, source)
    problems = [f"{source}: {problem}" for problem in found_problems]
    found: list[tuple[str, Requirement]] = []
    for number, raw in enumerate(text.split("\n"), 1):
        if "\\" in raw or "${" in raw:
            problems.append(f"{source}: line {number}: continued lines and variables are not allowed")
            continue
        line = re.sub(r"(^| )#.*$", "", raw).strip()
        if not line:
            continue
        if line.startswith("-r "):
            included = posixpath.normpath(posixpath.join(posixpath.dirname(source), line[3:].strip()))
            if included not in input_files() or included == source:
                problems.append(f"{source}: line {number}: includes {included}, which is not a locked input")
                continue
            if included in chain:
                problems.append(f"{source}: line {number}: {source} and {included} include each other")
                continue
            more, nested = direct_requirements(root, included, (*chain, source))
            found += more
            problems += nested
            continue
        try:
            requirement = Requirement(line)
        except InvalidRequirement:
            requirement = None
        # A name with a dot could be the file name of a local archive.
        if requirement is None or requirement.url or not _INPUT_NAME_RE.fullmatch(requirement.name):
            problems.append(f"{source}: not a named release range: {line[:80]} (line {number})")
            continue
        found.append((source, requirement))
    return found, problems


def dependency_closure(pins: dict[str, Pin], start: Iterable[str]) -> set[str]:
    """``start`` and everything the "via" notes say it needs, directly or not."""
    needs: dict[str, set[str]] = {}
    for pin in pins.values():
        for parent in pin.via:
            needs.setdefault(parent, set()).add(pin.name)
    seen: set[str] = set()
    todo = list(start)
    while todo:
        name = todo.pop()
        if name not in seen:
            seen.add(name)
            todo += needs.get(name, ())
    return seen


# --- offline check ---------------------------------------------------------------------------------------------------


def parse_cutoff(value: object, now: datetime) -> datetime:
    try:
        cutoff = datetime.strptime(str(value), CUTOFF_FORMAT).replace(tzinfo=timezone.utc)
    except ValueError:
        raise LockError(f"cut-off time {value!r} is not UTC in the form YYYY-MM-DDTHH:MM:SSZ") from None
    if cutoff > now - MIN_AGE:
        raise LockError(f"cut-off time {value} is less than {MIN_AGE.days} days ago")
    return cutoff


def exception_problems(entries: object, today: date) -> list[str]:
    """Format of the security exceptions: package, version, advisory and date, nothing else."""
    if not isinstance(entries, list):
        return ["security_exceptions is not a list"]
    problems = []
    seen = set()
    for index, entry in enumerate(entries):
        label = f"security exception {index}"
        if not isinstance(entry, dict) or set(entry) != set(EXCEPTION_FIELDS):
            problems.append(f"{label}: needs exactly {', '.join(EXCEPTION_FIELDS)}")
            continue
        if not all(isinstance(value, str) for value in entry.values()):
            problems.append(f"{label}: every field is text")
            continue
        values = entry
        if not re.fullmatch(_NAME, values["package"]):
            problems.append(f"{label}: package {values['package']!r} is not a normalized name")
        if values["package"] in seen:
            problems.append(f"{label}: {values['package']} has two exceptions")
        seen.add(values["package"])
        if not _is_version(values["version"]):
            problems.append(f"{label}: version {values['version']!r} is not one exact version")
        if not ADVISORY_RE.fullmatch(values["advisory"]):
            problems.append(f"{label}: advisory {values['advisory']!r} is not a GHSA, CVE or PYSEC ID")
        try:
            day = date.fromisoformat(values["date"])
        except ValueError:
            problems.append(f"{label}: date {values['date']!r} is not YYYY-MM-DD")
        else:
            if day.isoformat() != values["date"] or day > today:
                problems.append(f"{label}: date {values['date']} is in the future or not YYYY-MM-DD")
    return problems


def check(root: Path = ROOT, now: datetime | None = None) -> list[str]:
    """Every problem of the committed lists. Reads files only: no resolution, no network, no subprocess."""
    now = now or datetime.now(timezone.utc)
    try:
        manifest = json.loads((root / MANIFEST).read_bytes())
    except (OSError, ValueError) as exc:
        return [f"{MANIFEST}: cannot be read ({type(exc).__name__})"]
    expected_keys = {*SETTINGS, "cutoff", "security_exceptions", "inputs", "outputs"}
    if not isinstance(manifest, dict) or set(manifest) != expected_keys:
        return [f"{MANIFEST}: needs exactly {', '.join(sorted(expected_keys))}"]
    problems = [
        f"{MANIFEST}: {key} differs from scripts/lock_requirements.py"
        for key, value in SETTINGS.items()
        if manifest[key] != value
    ]
    try:
        parse_cutoff(manifest["cutoff"], now)
    except LockError as exc:
        problems.append(f"{MANIFEST}: {exc}")
    format_problems = exception_problems(manifest["security_exceptions"], now.date())
    problems += [f"{MANIFEST}: {problem}" for problem in format_problems]

    for kind, names in (("inputs", input_files()), ("outputs", list(LISTS))):
        recorded = manifest[kind]
        if not isinstance(recorded, dict) or set(recorded) != set(names):
            problems.append(f"{MANIFEST}: {kind} does not name exactly the expected files")
            continue
        for name in names:
            if not (root / name).is_file():
                problems.append(f"{name}: missing")
            elif _sha256((root / name).read_bytes()) != recorded[name]:
                problems.append(f"{name}: changed since the lists were generated")
    known = {MANIFEST, *LISTS, *input_files()}
    for path in sorted((root / LOCK_DIR).rglob("*")):
        name = path.relative_to(root).as_posix()
        if path.is_file() and name not in known:
            problems.append(f"{name}: not part of the generated lists")
    if any(not (root / name).is_file() for name in known):
        return problems
    problems += _content_problems(root)
    if not format_problems:
        locked = [load_list(root, name)[0] for name in (SHARED, GUEST)]
        for entry in manifest["security_exceptions"]:
            versions = {pins[entry["package"]].version for pins in locked if entry["package"] in pins}
            if versions != {entry["version"]}:
                problems.append(f"{MANIFEST}: security exception {entry['package']} is not locked at {entry['version']}")
    return problems


def _content_problems(root: Path) -> list[str]:
    """Contradictions between inputs and lists, which show even when the manifest was updated together with them.

    When someone changes the lists and the manifest together, other steps find what does not show here:
    - a hash PyPI does not publish, or an extra package that nothing requires: --verify;
    - an indirect package removed from every list, or switched off by a marker: the installation with hashes;
    - another real release inside the ranges: only pip-audit, if it is vulnerable, and the review of the change.
    """
    problems: list[str] = []
    parsed: dict[str, dict[str, Pin]] = {}
    for output in LISTS:
        parsed[output], found = load_list(root, output)
        problems += [f"{output}: {problem}" for problem in found]
    for output, (_, sources) in LISTS.items():
        pins = parsed[output]
        base = pins if output == GUEST else parsed[SHARED]
        direct: set[str] = set()
        for source in sources:
            requirements, found = direct_requirements(root, source)
            problems += [f"{output}: {problem}" for problem in found]
            for origin, requirement in requirements:
                name = canonicalize_name(requirement.name)
                direct.add(name)
                if name not in pins:
                    continue
                if not requirement.specifier.contains(pins[name].version, prereleases=True):
                    problems.append(f"{output}: {name} {pins[name].version} is outside {requirement} of {origin}")
                if not _covers(pins[name].marker, requirement.marker):
                    problems.append(f"{output}: {name} has a marker that {origin} does not have")
        needed = dependency_closure(base, direct)
        problems += [f"{output}: {name} is needed but not listed" for name in sorted(needed - set(pins))]
        problems += [f"{output}: {name} is listed but nothing needs it" for name in sorted(set(pins) - needed)]
        for name, pin in pins.items():
            shared = base.get(name)
            if shared and (pin.version, pin.marker, pin.hashes) != (shared.version, shared.marker, shared.hashes):
                problems.append(f"{output}: {name} differs from {SHARED}")
    return list(dict.fromkeys(problems))


def _marker_environments() -> list[dict[str, str]]:
    """The supported platforms with every Python version a marker can tell apart."""
    base = {"implementation_name": "cpython", "platform_python_implementation": "CPython"}
    linux = {"sys_platform": "linux", "platform_system": "Linux", "platform_machine": "x86_64", "os_name": "posix"}
    windows = {"sys_platform": "win32", "platform_system": "Windows", "platform_machine": "AMD64", "os_name": "nt"}
    versions = [(f"3.{minor}", f"3.{minor}.{patch}") for minor in range(11, 20) for patch in range(20)]
    return [
        {**base, **platform, "python_version": short, "python_full_version": full}
        for platform in (linux, windows)
        for short, full in versions
    ]


def _covers(marker: str, wanted: Marker | None) -> bool:
    """Whether a pin with ``marker`` is installed wherever its input asks for it."""
    if not marker or wanted is None:
        return not marker
    ours = Marker(marker)
    return all(ours.evaluate(env) for env in _marker_environments() if wanted.evaluate(env))


# --- online verification ---------------------------------------------------------------------------------------------


def fetch_release(name: str, version: str) -> dict:
    """PyPI's record of one release."""
    request = urllib.request.Request(
        f"https://pypi.org/pypi/{name}/{version}/json", headers={"Accept": "application/json"}
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return {"urls": []}
        raise LockError(f"PyPI answered {exc.code} for {name} {version}") from exc
    except (OSError, ValueError) as exc:
        raise LockError(f"PyPI could not be read for {name} {version}: {type(exc).__name__}") from exc


def verify(root: Path = ROOT, fetch: Callable[[str, str], dict] = fetch_release) -> tuple[list[str], list[str]]:
    """Problems and notes of the lists compared with PyPI's records.

    A problem is a hash that PyPI does not publish for that release, or a package that no direct requirement leads to
    by the published dependencies. A yanked release is only a note: it stays accepted.
    """
    locked: dict[tuple[str, str], dict[str, str]] = {}
    problems: list[str] = []
    lists: dict[str, dict[str, Pin]] = {}
    for output in LISTS:
        pins, found = load_list(root, output)
        lists[output] = pins
        problems += [f"{output}: {problem}" for problem in found]
        for pin in pins.values():
            for digest in pin.hashes:
                locked.setdefault((pin.name, pin.version), {}).setdefault(digest, output)
    if not locked:
        raise LockError("the lists hold no release to verify")
    releases = sorted(locked)
    with ThreadPoolExecutor(max_workers=8) as pool:
        records = list(pool.map(lambda release: fetch(*release), releases))
    notes = []
    for (name, version), record in zip(releases, records, strict=True):
        files = record.get("urls") or []
        published = {(item.get("digests") or {}).get("sha256") for item in files}
        for digest, output in sorted(locked[name, version].items()):
            if digest not in published:
                problems.append(f"{output}: PyPI does not publish {digest} for {name} {version}")
        if any(item.get("yanked") for item in files):
            notes.append(f"{name} {version} was yanked; plan an update")
    requires = {release: _required_names(record) for release, record in zip(releases, records, strict=True)}
    for output, pins in lists.items():
        problems += [f"{output}: {problem}" for problem in _unexplained(root, output, pins, requires)]
    return problems, notes


def _required_names(record: dict) -> set[str]:
    """Normalized names a release depends on; markers and extras are ignored."""
    entries = (record.get("info") or {}).get("requires_dist") or []
    names = [re.match(r"[A-Za-z0-9][A-Za-z0-9._-]*", str(entry).strip()) for entry in entries]
    return {canonicalize_name(name[0]) for name in names if name}


def _unexplained(
    root: Path, output: str, pins: dict[str, Pin], requires: dict[tuple[str, str], set[str]]
) -> list[str]:
    """Packages whose "via" note PyPI does not confirm, or whose confirmed parents lead to no direct requirement."""
    direct = {
        canonicalize_name(requirement.name)
        for source in LISTS[output][1]
        for _, requirement in direct_requirements(root, source)[0]
    }
    confirmed = {
        name: {
            parent for parent in pin.via if parent in pins and name in requires.get((parent, pins[parent].version), ())
        }
        for name, pin in pins.items()
    }
    reached = direct & set(pins)
    while more := {name for name in set(pins) - reached if confirmed[name] & reached}:
        reached |= more
    return [
        f"{name} has no confirmed path from a direct requirement: {', '.join(sorted(confirmed[name]))}"
        if confirmed[name]
        else f"{name} is not required by the parent it names: {', '.join(pins[name].via)}"
        for name in sorted(set(pins) - reached)
    ]


# --- generating ------------------------------------------------------------------------------------------------------


def _run(command: list[str], cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")


def tool_environment(config_home: Path) -> dict[str, str]:
    """The caller's environment without package index settings and user configuration; downloads of Python are off."""
    env = {
        key: value
        for key, value in os.environ.items()
        if key.upper() == "UV_CACHE_DIR" or not key.upper().startswith(("UV_", "PIP_", "PYTHON", "VIRTUAL_ENV"))
    }
    for key in ("APPDATA", "PROGRAMDATA", "XDG_CONFIG_HOME", "XDG_CONFIG_DIRS"):
        env[key] = str(config_home)
    env["UV_PYTHON_DOWNLOADS"] = "never"
    return env


def require_python(value: str, env: dict[str, str], cwd: Path) -> str:
    """The absolute path of an installed Python. A version number or a missing path stops here: nothing is fetched."""
    path = Path(value)
    if not path.is_file():
        raise LockError(f"no Python at {value!r}: pass the path of an installed interpreter (nothing is downloaded)")
    code = "import sys; print(sys.implementation.name, *sys.version_info[:2])"
    try:
        result = _run([str(path.resolve()), "-I", "-c", code], cwd, env)
    except OSError as exc:
        raise LockError(f"{value!r} cannot be run: {type(exc).__name__}") from exc
    match = re.fullmatch(r"cpython (\d+) (\d+)", result.stdout.strip())
    if result.returncode != 0 or not match or (int(match[1]), int(match[2])) < (3, 11):
        raise LockError(f"{value!r} is not CPython 3.11 or later")
    return str(path.resolve())


def require_uv(env: dict[str, str], cwd: Path) -> str:
    wanted = SETTINGS["tool"]["version"]
    uv = shutil.which("uv")
    if uv is None:
        raise LockError(f"uv {wanted} is not installed")
    found = _run([uv, "--version"], cwd, env).stdout.split()
    if found[:2] != ["uv", wanted]:
        raise LockError(f"uv {wanted} is required, found {' '.join(found[:2]) or 'nothing'}")
    return uv


def simplify_marker(marker: str) -> str:
    """Drop the part of a marker that only repeats the supported environments.

    Left in, it would make pip skip the package without an error on another machine type. The result is one of the
    forms that ``parse_list`` accepts; a marker with no equivalent among them stops the generation.
    """
    if not marker:
        return ""
    parsed = Marker(marker)
    environments = _marker_environments()
    expected = [parsed.evaluate(env) for env in environments]
    platforms = ["sys_platform == 'linux'", "sys_platform == 'win32'"]
    pythons = sorted(set(re.findall(_PYTHON, marker)))
    combined = [f"{python} and {platform}" for python in pythons for platform in platforms]
    if all(expected):
        return ""
    for candidate in (*platforms, *pythons, *combined):
        if [Marker(candidate).evaluate(env) for env in environments] == expected:
            return candidate
    raise LockError(f"unsupported marker: {marker}")


def format_list(output: str, resolved: str, shared: dict[str, Pin]) -> str:
    """The committed form of a resolver result: own header, short markers and one "via" line for each package.

    The constraint file is left out of the notes: whether a version was held or found must not change the list. A
    group takes its markers from ``shared``: they cover the needs of every group, so all lists agree line by line.
    """
    lines = header_lines(output)
    parents: set[str] = set()

    def finish_entry() -> None:
        if parents:
            lines.append(f"    # via {', '.join(sorted(parents))}")
            parents.clear()

    for line in resolved.splitlines():
        if line.startswith("    #"):
            parent = line.strip().lstrip("#").strip().removeprefix("via").strip()
            if parent and not parent.startswith("-c "):
                parents.add(parent)
            continue
        if not line.startswith(" "):
            finish_entry()
            head, _, marker = line.removesuffix(" \\").partition(" ; ")
            name = head.partition("==")[0]
            marker = shared[name].marker if name in shared else simplify_marker(marker)
            line = head + (f" ; {marker}" if marker else "") + " \\"
        lines.append(line)
    finish_entry()
    return "\n".join(lines) + "\n"


def compile_command(
    uv: str, python: str, output: str, cutoff: str, exceptions: list[dict], constraints: Iterable[str]
) -> list[str]:
    command = [uv, "pip", "compile", *LISTS[output][1], "--output-file", output]
    command += ["--python", python, "--no-python-downloads", "--python-version", SETTINGS["python"], "--universal"]
    command += ["--fork-strategy", "fewest", "--generate-hashes", "--only-binary", ":all:", "--no-header", "--quiet"]
    command += ["--default-index", SETTINGS["index"], "--exclude-newer", cutoff]
    for entry in exceptions:
        until = date.fromisoformat(entry["date"]) + timedelta(days=1)
        command += ["--exclude-newer-package", f"{entry['package']}={until.isoformat()}T00:00:00Z"]
    for name in constraints:
        command += ["--constraints", name]
    return command


class Generator:
    """Resolves in a private copy of the inputs, so a failure leaves the committed lists as they were."""

    def __init__(self, root: Path, stage: Path, python: str) -> None:
        self.root, self.stage = root, stage
        (stage / "config").mkdir()
        self.work = stage / "work"
        self.work.mkdir()
        self.env = tool_environment(stage / "config")
        self.python = require_python(python, self.env, self.work)
        self.uv = require_uv(self.env, self.work)
        for name in input_files():
            self._write(name, (root / name).read_bytes())
        problems = [problem for name in input_files() for problem in direct_requirements(self.work, name)[1]]
        if problems:
            raise LockError("\n".join(dict.fromkeys(problems)))
        environments = json.dumps(SETTINGS["environments"])
        self._write("pyproject.toml", f"[tool.uv]\nenvironments = {environments}\n".encode())

    def _write(self, name: str, data: bytes) -> None:
        path = self.work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def _tool(self, command: list[str], what: str) -> None:
        result = _run(command, self.work, self.env)
        if result.returncode != 0:
            message = (result.stderr or result.stdout).strip()
            raise (NoSolution if _NO_SOLUTION in message else LockError)(f"{what} failed:\n{message}")

    def resolve(
        self, output: str, cutoff: str, exceptions: list[dict], keep: dict[str, Pin], fixed: set[str]
    ) -> None:
        """Resolve one list. ``keep`` holds the versions to prefer; those named in ``fixed`` cannot change at all."""
        constraints = [f"{entry['package']}=={entry['version']}" for entry in exceptions]
        excepted = {entry["package"] for entry in exceptions}
        constraints += [f"{name}=={keep[name].version}" for name in sorted(fixed - excepted)]
        self._write("constraints.txt", ("\n".join(constraints) + "\n").encode())
        (self.work / output).parent.mkdir(parents=True, exist_ok=True)
        (self.work / output).unlink(missing_ok=True)
        if keep:  # the resolver prefers what its output file already holds
            preferred = [f"{name}=={pin.version}" for name, pin in keep.items() if name not in excepted]
            self._write(output, ("\n".join(preferred) + "\n").encode())
        files = ["constraints.txt"] if output in (SHARED, GUEST) else [SHARED]
        self._tool(compile_command(self.uv, self.python, output, cutoff, exceptions, files), f"Resolving {output}")
        shared = {} if output in (SHARED, GUEST) else self.pins(SHARED)
        resolved = (self.work / output).read_text(encoding="utf-8")
        self._write(output, format_list(output, resolved, shared).encode())

    def pins(self, output: str) -> dict[str, Pin]:
        pins, problems = load_list(self.work, output)
        if problems or not pins:
            raise LockError(f"{output}: unexpected resolver output: {'; '.join(problems) or 'empty'}")
        return pins

    def check_wheels(self, output: str) -> None:
        for target in SETTINGS["targets"]:
            command = [self.uv, "pip", "install", "--dry-run", "--target", str(self.stage / "target")]
            command += ["--python", self.python, "--no-python-downloads", "--python-version", target["python"]]
            command += ["--python-platform", target["platform"], "--require-hashes", "--only-binary", ":all:", "--quiet"]
            command += ["--default-index", SETTINGS["index"], "--requirements", output]
            self._tool(command, f"{output} on {target['platform']} with Python {target['python']}")

    def finish(self, cutoff: str, exceptions: list[dict]) -> None:
        """Resolve the groups, test every list, then replace the committed files."""
        for output in LISTS:
            if output not in (SHARED, GUEST):
                self.resolve(output, cutoff, exceptions, {}, set())
            self.check_wheels(output)
        problems = _content_problems(self.work)
        if problems:
            raise LockError("the generated lists are inconsistent:\n" + "\n".join(problems))
        manifest = {
            **SETTINGS,
            "cutoff": cutoff,
            "security_exceptions": sorted(exceptions, key=lambda entry: entry["package"]),
            "inputs": {name: _sha256((self.work / name).read_bytes()) for name in input_files()},
            "outputs": {name: _sha256((self.work / name).read_bytes()) for name in LISTS},
        }
        self._write(MANIFEST, (json.dumps(manifest, indent=2) + "\n").encode())
        for name in (*LISTS, MANIFEST):
            target = self.root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((self.work / name).read_bytes())


def _versions(pins: dict[str, Pin]) -> dict[str, str]:
    return {name: pin.version for name, pin in pins.items()}


def changes(old: dict[str, Pin], new: dict[str, Pin]) -> dict[str, tuple[str, str]]:
    before, after = _versions(old), _versions(new)
    return {
        name: (before.get(name, "-"), after.get(name, "-"))
        for name in sorted({*before, *after})
        if before.get(name) != after.get(name)
    }


def _resolve_security(generator: Generator, output: str, cutoff: str, exceptions: list[dict], names: set[str]) -> None:
    """Move the named packages only; let their own dependencies follow when the new versions need it."""
    old = _committed(generator.root, output)
    try:
        generator.resolve(output, cutoff, exceptions, old, set(old) - names)
    except NoSolution:
        try:
            generator.resolve(output, cutoff, exceptions, old, set(old) - dependency_closure(old, names))
        except NoSolution as exc:
            newer = _newer_than_cutoff(generator, output, cutoff, exceptions, names, old)
            if not newer:
                raise
            options = " ".join(f'--security "{name}=={version}"' for name, version in newer.items())
            raise LockError(
                f"{output}: the security release needs packages that are newer than the cut-off time. "
                f"Review them and name them as well: {options}"
            ) from exc
    new = generator.pins(output)
    allowed = dependency_closure(old, names) | dependency_closure(new, names)
    unrelated = sorted(set(changes(old, new)) - allowed)
    if unrelated:
        raise LockError(f"{output}: the security exception would also move unrelated packages: {', '.join(unrelated)}")


def _newer_than_cutoff(
    generator: Generator, output: str, cutoff: str, exceptions: list[dict], names: set[str], old: dict[str, Pin]
) -> dict[str, str]:
    """What a security release needs from after the cut-off time; empty when that is not why there is no solution."""
    latest = max(date.fromisoformat(entry["date"]) for entry in exceptions) + timedelta(days=1)
    try:
        generator.resolve(
            output, f"{latest.isoformat()}T00:00:00Z", exceptions, old, set(old) - dependency_closure(old, names)
        )
    except NoSolution:
        return {}
    newer = {}
    for name, (_, version) in changes(old, generator.pins(output)).items():
        if name in names or version == "-":
            continue
        uploads = [str(item["upload_time_iso_8601"]) for item in fetch_release(name, version).get("urls") or []]
        if uploads and min(uploads)[:19] >= cutoff[:19]:  # both are UTC in ISO 8601
            newer[name] = version
    return newer


def _committed(root: Path, output: str) -> dict[str, Pin]:
    """The current list as a starting point; ``_require_recorded`` has compared it with the manifest."""
    pins, problems = load_list(root, output)
    if problems:
        raise LockError(f"{output}: cannot start from this list: {problems[0]}")
    return pins


def _require_recorded(root: Path, manifest: dict) -> None:
    """The versions the exceptions build on must be the generated ones, or a changed list would become the new one."""
    recorded = manifest.get("outputs")
    for output in (SHARED, GUEST):
        path = root / output
        digest = recorded.get(output) if isinstance(recorded, dict) else None
        if not path.is_file() or _sha256(path.read_bytes()) != digest:
            raise LockError(
                f"{output}: missing or not the list that {MANIFEST} records, and the security exceptions build on its "
                "versions: restore the file from git and run this again"
            )


def _resolve_again(generator: Generator, output: str, cutoff: str, exceptions: list[dict]) -> None:
    """Resolve under the recorded conditions.

    Without exceptions these conditions alone decide. With one, the list also depends on the versions it started from:
    the replaced release may have held another package back. Those versions stay as long as the inputs allow it.
    """
    if not exceptions:
        generator.resolve(output, cutoff, [], {}, set())
        return
    old = _committed(generator.root, output)
    try:
        generator.resolve(output, cutoff, exceptions, old, set(old))
    except NoSolution:  # an input changed
        generator.resolve(output, cutoff, exceptions, old, set())


def _load_manifest(root: Path, today: date) -> dict | None:
    """The recorded conditions, checked before anything is generated from them."""
    if not (root / MANIFEST).is_file():
        return None
    try:
        manifest = json.loads((root / MANIFEST).read_bytes())
    except ValueError:
        raise LockError(f"{MANIFEST}: cannot be read") from None
    if not isinstance(manifest, dict) or not {"cutoff", "security_exceptions"} <= set(manifest):
        raise LockError(f"{MANIFEST}: needs cutoff and security_exceptions")
    problems = exception_problems(manifest["security_exceptions"], today)
    if problems:
        raise LockError(f"{MANIFEST}: {'; '.join(problems)}")
    return manifest


def generate(
    python: str,
    *,
    root: Path = ROOT,
    update: bool = False,
    cutoff: str | None = None,
    security: list[dict] | None = None,
    now: datetime | None = None,
) -> dict[str, dict[str, tuple[str, str]]]:
    """Write the lists and the manifest; return the version changes of the shared list and the guest list."""
    now = now or datetime.now(timezone.utc)
    manifest = _load_manifest(root, now.date())
    if manifest is None and not update:
        raise LockError(f"{MANIFEST} does not exist: use --update for the first lists")
    exceptions = list(manifest["security_exceptions"]) if manifest else []
    if update:
        cutoff = cutoff or (now - MIN_AGE).strftime("%Y-%m-%dT00:00:00Z")
    else:
        cutoff = manifest["cutoff"]
    parse_cutoff(cutoff, now)
    problems = exception_problems(security or [], now.date())
    if problems:
        raise LockError("; ".join(problems))
    names = {entry["package"] for entry in security or []}
    exceptions = [entry for entry in exceptions if entry["package"] not in names] + (security or [])
    if exceptions and not update:
        _require_recorded(root, manifest)
    old = {
        output: load_list(root, output)[0] if (root / output).is_file() else {}
        for output in (SHARED, GUEST)
    }
    with tempfile.TemporaryDirectory(prefix="rh-lock-") as folder:
        generator = Generator(root, Path(folder), python)
        if security:
            for output in (SHARED, GUEST):
                _resolve_security(generator, output, cutoff, exceptions, names)
            unused = names - set(generator.pins(SHARED)) - set(generator.pins(GUEST))
            if unused:
                raise LockError(f"not a locked package: {', '.join(sorted(unused))}")
        elif update:
            if exceptions:
                exceptions = _still_needed(generator, cutoff, exceptions)
            for output in (SHARED, GUEST):
                generator.resolve(output, cutoff, exceptions, {}, set())
        else:
            for output in (SHARED, GUEST):
                _resolve_again(generator, output, cutoff, exceptions)
        moved = {output: changes(old[output], generator.pins(output)) for output in (SHARED, GUEST)}
        generator.finish(cutoff, exceptions)
    return moved


def _still_needed(generator: Generator, cutoff: str, exceptions: list[dict]) -> list[dict]:
    """The smallest set of exceptions with which a regular update reaches every fixed version.

    An exception that the inputs no longer allow is out from the start. The others are tried in sets, smallest first
    and by package name, because some belong together; so the order in the manifest does not matter. Each set costs two
    resolutions, which is fine for the few exceptions there are between two updates.
    """
    ranges = [
        requirement
        for output in (SHARED, GUEST)
        for source in LISTS[output][1]
        for _, requirement in direct_requirements(generator.work, source)[0]
    ]
    allowed = [
        entry
        for entry in sorted(exceptions, key=lambda entry: entry["package"])
        if all(
            requirement.specifier.contains(entry["version"], prereleases=True)
            for requirement in ranges
            if canonicalize_name(requirement.name) == entry["package"]
        )
    ]
    for size in range(len(allowed)):
        print(f"Trying sets of {size} of {len(allowed)} security exceptions", file=sys.stderr)  # can take long
        for chosen in itertools.combinations(allowed, size):
            try:
                if not _below(generator, cutoff, list(chosen), exceptions):
                    return list(chosen)
            except NoSolution:
                continue
    below = _below(generator, cutoff, allowed, exceptions)  # no solution here either: stop with that error
    if below:
        raise LockError(
            f"the inputs hold a package below its security exception: {', '.join(below)}. Raise its lower limit in the "
            "input file, or name a newer fixed release with --security"
        )
    return allowed


def _below(generator: Generator, cutoff: str, chosen: list[dict], exceptions: list[dict]) -> list[str]:
    """Resolve with the ``chosen`` exceptions; the packages that stay below the version of any exception."""
    below = []
    for output in (SHARED, GUEST):
        generator.resolve(output, cutoff, chosen, {}, set())
        pins = generator.pins(output)
        below += [
            f"{entry['package']} {pins[entry['package']].version} instead of {entry['version']}"
            for entry in exceptions
            if entry["package"] in pins and Version(pins[entry["package"]].version) < Version(entry["version"])
        ]
    return list(dict.fromkeys(below))


# --- command line ----------------------------------------------------------------------------------------------------


def _security_entries(values: list[str], advisory: str | None, now: datetime) -> list[dict]:
    if not advisory:
        raise LockError("--security needs --advisory")
    entries = []
    for value in values:
        package, _, version = value.partition("==")
        entries.append(
            {
                "package": canonicalize_name(package.strip()),
                "version": version.strip(),
                "advisory": advisory,
                "date": now.date().isoformat(),
            }
        )
    return entries


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate and check the hash-pinned dependency lists.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="offline check of the committed lists")
    mode.add_argument("--verify", action="store_true", help="--check, then compare hashes and dependencies with PyPI")
    mode.add_argument("--update", action="store_true", help="move the cut-off time (regular update)")
    mode.add_argument("--security", action="append", metavar="NAME==VERSION", help="move this package only (repeatable)")
    parser.add_argument("--python", help="path of an installed Python; required to generate")
    parser.add_argument("--cutoff", help="with --update: UTC time, YYYY-MM-DDTHH:MM:SSZ, at least 14 days ago")
    parser.add_argument("--advisory", help="with --security: GHSA, CVE or PYSEC ID")
    args = parser.parse_args(argv)
    if args.cutoff and not args.update:
        parser.error("--cutoff needs --update")
    if args.advisory and not args.security:
        parser.error("--advisory needs --security")
    try:
        if args.check or args.verify:
            problems = check()
            if args.verify and not any(problem.endswith(": missing") for problem in problems):
                unpublished, notes = verify()
                problems += [problem for problem in unpublished if problem not in problems]
                for note in notes:
                    print(f"[NOTE] {note}")
            for problem in problems:
                print(f"[FAIL] {problem}")
            print("Dependency lists: " + ("failed." if problems else "passed."))
            return 1 if problems else 0
        if not args.python:
            parser.error("generating needs --python <path of an installed Python>")
        security = _security_entries(args.security, args.advisory, datetime.now(timezone.utc)) if args.security else None
        moved = generate(args.python, update=args.update, cutoff=args.cutoff, security=security)
    except LockError as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        return 1
    for output, versions in moved.items():
        print(f"{output}: {len(versions)} version changes")
        for name, (before, after) in versions.items():
            print(f"  {name}: {before} -> {after}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
