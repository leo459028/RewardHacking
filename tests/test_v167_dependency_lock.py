"""v1.6.7 D18, D19, D33: the hash-pinned dependency lists and the script that writes and checks them (T46, T47).

No test uses the network: the resolver and PyPI are replaced by recorded answers.
"""

from __future__ import annotations

import hashlib
import io
import itertools
import json
import re
import shutil
import socket
import subprocess
import sys
import urllib.error
from datetime import datetime, timezone
from pathlib import Path

import pytest
from pip._internal.req.req_file import parse_requirements

from scripts import lock_requirements as lock

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
CUTOFF = "2026-12-11T00:00:00Z"
IMAGE = "requirements/lock/image.txt"
TAIL = " \\\n    --hash=sha256:" + "a" * 64 + "\n    # via h11"  # the rest of a well-formed entry
ENTRY = {"package": "beta", "version": "2.1", "advisory": "GHSA-2345-6789-cfgh", "date": "2026-12-20"}


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("this test must not use the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)


@pytest.fixture
def tree(tmp_path) -> Path:
    """A copy of the committed inputs, lists and manifest."""
    root = tmp_path / "tree"
    for name in (*lock.input_files(), *lock.LISTS, lock.MANIFEST):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, root / name)
    return root


def _read(root: Path, name: str) -> str:
    return (root / name).read_text(encoding="utf-8")


def _write(root: Path, name: str, text: str) -> None:
    (root / name).parent.mkdir(parents=True, exist_ok=True)
    (root / name).write_bytes(text.encode())


def _manifest(root: Path) -> dict:
    return json.loads(_read(root, lock.MANIFEST))


def _set_manifest(root: Path, **values) -> None:
    _write(root, lock.MANIFEST, json.dumps({**_manifest(root), **values}, indent=2) + "\n")


def _rehash(root: Path) -> None:
    """Make the manifest agree with the files again, as someone who edits both would."""
    data = _manifest(root)
    for kind in ("inputs", "outputs"):
        data[kind] = {name: hashlib.sha256((root / name).read_bytes()).hexdigest() for name in data[kind]}
    _set_manifest(root, **data)


def _entry(text: str, name: str) -> str:
    """The lines of one package: its pin, hashes and notes."""
    match = re.search(rf"^{re.escape(name)}==.*\n(?: +.*\n)+", text, re.M)
    assert match, name
    return match[0]


def _snapshot(root: Path) -> dict[str, bytes]:
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*") if path.is_file()}


# --- T46: the offline check ------------------------------------------------------------------------------------------


def test_t46_the_committed_lists_pass():
    assert lock.check(ROOT) == []


def test_t46_an_input_changed_without_new_lists_fails(tree):
    _write(tree, "requirements.txt", _read(tree, "requirements.txt") + "# one more line\n")
    assert lock.check(tree, NOW) == ["requirements.txt: changed since the lists were generated"]


def test_t46_a_removed_indirect_package_fails(tree):
    text = _read(tree, IMAGE)
    _write(tree, IMAGE, text.replace(_entry(text, "h11"), ""))
    assert f"{IMAGE}: changed since the lists were generated" in lock.check(tree, NOW)
    # The content still shows it when the manifest was updated as well.
    _rehash(tree)
    assert lock.check(tree, NOW) == [f"{IMAGE}: h11 is needed but not listed"]


@pytest.mark.parametrize(
    ("package", "position"),
    # Every platform's wheels are listed, so the first and the last hash cannot both be the one installed here.
    # uvloop has no Windows wheel and pywin32 no Linux wheel: one of them is never installed on this platform.
    [("pydantic-core", 0), ("pydantic-core", -1), ("uvloop", 0), ("pywin32", 0)],
)
def test_t46_any_changed_hash_fails_also_one_this_platform_never_installs(tree, package, position):
    text = _read(tree, lock.SHARED)
    entry = _entry(text, package)
    digest = re.findall(r"sha256:([0-9a-f]{64})", entry)[position]
    changed = ("0" if digest[0] != "0" else "1") + digest[1:]
    _write(tree, lock.SHARED, text.replace(entry, entry.replace(digest, changed)))
    assert f"{lock.SHARED}: changed since the lists were generated" in lock.check(tree, NOW)


def test_t46_every_list_is_covered_by_the_manifest(tree):
    assert set(_manifest(tree)["outputs"]) == set(lock.LISTS) and lock.GUEST in lock.LISTS
    for name in lock.LISTS:
        original = _read(tree, name)
        _write(tree, name, original.replace("--hash=sha256:", "--hash=sha256:f", 1))
        assert f"{name}: changed since the lists were generated" in lock.check(tree, NOW), name
        _write(tree, name, original)
    assert lock.check(tree, NOW) == []


def test_t46_the_check_reads_files_only(tree, monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("--check must not start a program")

    monkeypatch.setattr(subprocess, "Popen", refuse)
    monkeypatch.setattr(lock.shutil, "which", refuse)
    monkeypatch.setattr(lock.urllib.request, "urlopen", refuse)
    assert lock.check(tree, NOW) == []


@pytest.mark.parametrize(
    "line",
    [
        "--index-url https://packages.example.invalid/simple",
        "--extra-index-url https://packages.example.invalid/simple",
        "--find-links ./wheels",
        "-e ./local",
        "./local/pkg-1.0-py3-none-any.whl",
        "/srv/wheels/pkg-1.0-py3-none-any.whl",
        f"pkg @ https://packages.example.invalid/pkg-1.0-py3-none-any.whl{TAIL}",
        f"pkg @ file:///srv/pkg-1.0-py3-none-any.whl{TAIL}",
        f"pkg>=1.0{TAIL}",
        f"pkg==1.*{TAIL}",
        f"pkg==1.0+local.zip{TAIL}",
        f"pkg==${{RH_LOCK_TEST}}{TAIL}",
        f"pkg==1.0 ; python_version > '3' or 'a' == 'a'{TAIL}",
        "pkg==1.0",
        "pkg==1.0 \\\n    # via h11",
        f"pkg==1.0{TAIL}".replace("sha256:", "md5:"),
        f"pkg==1.0{TAIL}".replace("\n    # via", " --index-url https://packages.example.invalid/simple\n    # via"),
        f"pkg==1.0{TAIL}\n    # via h11",
        f"pkg==1.0{TAIL}".replace("via h11", "note"),
        "# a free comment",
    ],
)
def test_t46_only_hashed_releases_of_the_index_are_allowed(tree, line):
    _write(tree, IMAGE, _read(tree, IMAGE) + line + "\n")
    _rehash(tree)
    problems = lock.check(tree, NOW)
    assert [problem for problem in problems if problem.startswith(f"{IMAGE}: line ")] == problems[:1], problems
    # Only an entry that is complete before the extra line is read as a package at all.
    assert problems[1:] in ([], [f"{IMAGE}: pkg is listed but nothing needs it"])


@pytest.mark.parametrize("line", ["pkg @ https://packages.example.invalid/pkg.whl", "--index-url https://x.invalid", "./pkg"])
def test_t46_an_input_with_a_url_path_or_option_fails(tree, line):
    _write(tree, "requirements-corpus.txt", _read(tree, "requirements-corpus.txt") + line + "\n")
    _rehash(tree)
    problems = lock.check(tree, NOW)
    assert problems and all("requirements-corpus.txt: not a named release range" in problem for problem in problems)


def test_t46_a_locked_version_outside_the_input_range_fails(tree):
    _write(tree, "requirements.txt", _read(tree, "requirements.txt").replace("httpx>=0.27.0", "httpx>=99"))
    _rehash(tree)
    problems = lock.check(tree, NOW)
    assert any(problem.startswith(f"{IMAGE}: httpx ") and "is outside httpx>=99" in problem for problem in problems)


def test_t46_a_group_that_leaves_the_shared_versions_fails(tree):
    text = _read(tree, IMAGE)
    entry = _entry(text, "h11")
    _write(tree, IMAGE, text.replace(entry, re.sub(r"==\S+", "==0.0.1", entry, count=1)))
    _rehash(tree)
    assert lock.check(tree, NOW) == [f"{IMAGE}: h11 differs from {lock.SHARED}"]


def test_t46_unexpected_missing_and_reconfigured_files_fail(tree):
    _write(tree, "requirements/lock/extra.txt", "")
    assert lock.check(tree, NOW) == ["requirements/lock/extra.txt: not part of the generated lists"]
    (tree / "requirements/lock/extra.txt").unlink()
    _set_manifest(tree, index="https://packages.example.invalid/simple")
    assert lock.check(tree, NOW) == [f"{lock.MANIFEST}: index differs from scripts/lock_requirements.py"]
    _set_manifest(tree, index=lock.SETTINGS["index"])
    (tree / IMAGE).unlink()
    assert lock.check(tree, NOW) == [f"{IMAGE}: missing"]
    (tree / lock.MANIFEST).unlink()
    assert lock.check(tree, NOW) == [f"{lock.MANIFEST}: cannot be read (FileNotFoundError)"]


@pytest.mark.parametrize("cutoff", ["2026-12-11T12:00:01Z", "2026-12-11", "2026-12-11T00:00:00+08:00", None])
def test_t46_a_cutoff_that_is_too_recent_or_not_utc_fails(tree, cutoff):
    _set_manifest(tree, cutoff=cutoff)
    problems = lock.check(tree, NOW)
    assert len(problems) == 1 and "cut-off time" in problems[0]


def test_t46_command_line_exit_codes(monkeypatch, capsys):
    monkeypatch.setattr(lock, "check", lambda: ["x: changed"])
    assert lock.main(["--check"]) == 1 and "[FAIL] x: changed" in capsys.readouterr().out
    monkeypatch.setattr(lock, "check", lambda: [])
    assert lock.main(["--check"]) == 0
    monkeypatch.setattr(lock, "verify", lambda: (["y: not published"], ["z was yanked"]))
    assert lock.main(["--verify"]) == 1
    # --verify reports the problems of both layers.
    monkeypatch.setattr(lock, "check", lambda: ["x: changed"])
    capsys.readouterr()
    assert lock.main(["--verify"]) == 1
    assert capsys.readouterr().out.count("[FAIL]") == 2
    monkeypatch.setattr(lock, "verify", lambda: ([], ["z was yanked"]))
    assert lock.main(["--verify"]) == 1 and "[FAIL] x: changed" in capsys.readouterr().out
    monkeypatch.setattr(lock, "check", lambda: [])
    assert lock.main(["--verify"]) == 0 and "[NOTE] z was yanked" in capsys.readouterr().out


def _pip_view(path: Path) -> list[tuple[str, tuple[str, ...]]]:
    """What pip itself reads: every requirement with its hashes."""
    found = []
    for item in parse_requirements(str(path), session=None):
        hashes = ((item.options or {}).get("hashes") or {}).get("sha256", [])
        found.append((" ".join(item.requirement.split()), tuple(sorted(hashes))))
    return sorted(found)


def test_t46_pip_reads_exactly_what_the_check_reads():
    for name in lock.LISTS:
        ours = [
            (f"{pin.name}=={pin.version}" + (f" ; {pin.marker}" if pin.marker else ""), tuple(sorted(pin.hashes)))
            for pin in _pins(name).values()
        ]
        assert _pip_view(ROOT / name) == sorted(ours), name


HIDDEN = b"evil==1.0 --hash=sha256:" + b"a" * 64
UTF7 = b"# note +AAo-evil==1.0 --hash+AD0-sha256:" + b"a" * 64 + b"\n"
TAMPERINGS = {
    "encoding in line 1": lambda data: b"# coding: utf-7\n" + UTF7 + data,
    "encoding in line 2": lambda data: b"# x\n# -*- coding=utf-7 -*-\n" + UTF7 + data,
    "encoding, no space": lambda data: b"#coding:utf-7\n" + UTF7 + data,
    "carriage return in a comment": lambda data: data + b"# note\r" + HIDDEN + b"\n",
    "form feed in a comment": lambda data: data + b"# note\x0c" + HIDDEN + b"\n",
    "file separator in a comment": lambda data: data + b"# note\x1c" + HIDDEN + b"\n",
    "next line character in a comment": lambda data: data + b"# note\xc2\x85" + HIDDEN + b"\n",
    "line separator in a comment": lambda data: data + b"# note\xe2\x80\xa8" + HIDDEN + b"\n",
    "UTF-16 with a byte order mark": lambda data: (data + HIDDEN + b"\n").decode().encode("utf-16"),
    "comment that continues": lambda data: data + b"zeta==1.0 # note \\\n" + HIDDEN + b"\n",
    "environment variable": lambda data: data + b"${RH_LOCK_TEST}==1.0\n",
}


@pytest.mark.parametrize("name", [IMAGE, lock.GUEST, "requirements.txt", "requirements/lock/inputs/audit.in"])
@pytest.mark.parametrize("change", TAMPERINGS)
def test_t46_a_requirement_only_pip_would_see_fails(tree, monkeypatch, name, change):
    monkeypatch.setenv("RH_LOCK_TEST", "evil")
    monkeypatch.setattr("locale.getpreferredencoding", lambda *args: "utf-8")  # as on Linux; pip decodes with it
    original = _pip_view(tree / name)
    (tree / name).write_bytes(TAMPERINGS[change]((tree / name).read_bytes()))
    assert _pip_view(tree / name) != original  # pip really reads something else
    _rehash(tree)
    problems = lock.check(tree, NOW)
    assert any(name in problem and "line " in problem for problem in problems), problems
    if name in lock.LISTS:
        answers = {**_recorded(tree), ("evil", "1.0"): {"urls": []}}
        assert any(name in problem for problem in lock.verify(tree, lambda *key: answers.get(key, {"urls": []}))[0])


@pytest.mark.parametrize("line", ["httpx>=0.27.0 # note \\", "httpx>=0.27.0 ; os_name != '${RH_LOCK_TEST}'"])
def test_t46_an_input_with_a_continued_line_or_a_variable_fails(tree, line):
    # pip joins the next line to the comment, and fills in the variable; this script does neither.
    _write(tree, "requirements.txt", f"{line}\n" + _read(tree, "requirements.txt"))
    _rehash(tree)
    expected = f"{IMAGE}: requirements.txt: line 1: continued lines and variables are not allowed"
    assert expected in lock.check(tree, NOW)


def test_t46_inputs_that_include_each_other_fail(tree, small):
    for root in (tree, small):
        _write(root, "requirements.txt", "-r requirements-dev.txt\n" + _read(root, "requirements.txt"))
        _write(root, "requirements-dev.txt", "-r requirements.txt\n" + _read(root, "requirements-dev.txt"))
        _rehash(root)
        assert any("include each other" in problem for problem in lock.check(root, NOW))
    with pytest.raises(lock.LockError, match="include each other"):
        lock.generate(sys.executable, root=small, now=NOW)


def test_t46_a_byte_order_mark_fails(tree):
    for name in (IMAGE, "requirements.txt"):
        original = (tree / name).read_bytes()
        (tree / name).write_bytes(b"\xef\xbb\xbf" + original)
        _rehash(tree)
        assert any(f"{name}: line 1: " in problem for problem in lock.check(tree, NOW)), name
        (tree / name).write_bytes(original)


def test_t46_a_changed_header_or_a_note_about_an_unknown_source_fails(tree):
    text = _read(tree, IMAGE)
    for changed in (text.replace("do not edit", "edit"), text.split("\n", 1)[1], text.rstrip("\n")):
        _write(tree, IMAGE, changed)
        _rehash(tree)
        assert any(problem.startswith(f"{IMAGE}: ") for problem in lock.check(tree, NOW))
    entry = _entry(text, "h11")
    for note in ("-r nowhere.txt", "nowhere"):
        _write(tree, IMAGE, text.replace(entry, re.sub(r"# via .*", f"# via {note}", entry)))
        _rehash(tree)
        assert f"{IMAGE}: h11 names an unknown source: {note}" in lock.check(tree, NOW)


def _mark_everywhere(root: Path, name: str, marker: str) -> None:
    for output in lock.LISTS:
        _write(root, output, re.sub(rf"^({name}==\S+) \\$", rf"\1 ; {marker} \\", _read(root, output), flags=re.M))
    _rehash(root)


def test_t46_a_marker_the_input_does_not_have_fails(tree):
    _mark_everywhere(tree, "httpx", "sys_platform == 'win32'")
    problems = lock.check(tree, NOW)
    assert f"{IMAGE}: httpx has a marker that requirements.txt does not have" in problems
    assert all("httpx has a marker" in problem for problem in problems)


def test_t46_a_marker_must_cover_the_marker_of_the_input(tree):
    changed = _read(tree, "requirements.txt").replace("httpx>=0.27.0", "httpx>=0.27.0 ; sys_platform == 'linux'")
    _write(tree, "requirements.txt", changed)
    _mark_everywhere(tree, "httpx", "sys_platform == 'linux'")
    assert lock.check(tree, NOW) == []
    _write(tree, "requirements.txt", changed.replace("'linux'", "'win32'"))
    _rehash(tree)
    assert f"{IMAGE}: httpx has a marker that requirements.txt does not have" in lock.check(tree, NOW)


@pytest.mark.parametrize(
    "marker", ["platform_machine == 'riscv'", "sys_platform == 'darwin'", "python_version < '3'", "extra == 'x'"]
)
def test_t46_a_marker_outside_the_known_forms_fails(tree, marker):
    _mark_everywhere(tree, "h11", marker)
    assert any(re.match(rf"{re.escape(IMAGE)}: line \d+: ", problem) for problem in lock.check(tree, NOW))


# --- the committed lists (D19) ---------------------------------------------------------------------------------------


def _pins(name: str) -> dict[str, lock.Pin]:
    pins, problems = lock.load_list(ROOT, name)
    assert problems == []
    return pins


def test_groups_hold_only_what_they_need():
    image, otel, migrations = (_pins(f"requirements/lock/{name}.txt") for name in ("image", "image-otel", "migrations"))
    assert "docker" in image and "docker" not in migrations and set(migrations) < set(image) < set(otel)
    # FastAPI itself needs the OpenTelemetry API; the SDK and the exporter belong to the other image only.
    assert "opentelemetry-sdk" in otel and {name for name in image if "telemetry" in name} == {"opentelemetry-api"}
    for tool in ("pytest", "ruff", "pip-audit", "playwright", "pyarrow"):
        assert tool in _pins(lock.SHARED) and tool not in otel
    guest = {name for name, pin in _pins(lock.GUEST).items() if not pin.marker}
    assert guest == {"pytest", "coverage", "iniconfig", "packaging", "pluggy", "pygments"}


def test_markers_never_skip_the_packages_of_another_machine():
    # A marker with the machine type makes pip install nothing, without an error, on any other machine.
    markers = {pin.marker for name in lock.LISTS for pin in _pins(name).values()}
    assert markers == {"", "sys_platform == 'linux'", "sys_platform == 'win32'", "python_full_version < '3.11.3'"}
    windows = "implementation_name == 'cpython' and platform_machine == 'AMD64' and sys_platform == 'win32'"
    both = f"({windows}) or (platform_machine == 'x86_64' and sys_platform == 'linux')"
    assert lock.simplify_marker(windows) == "sys_platform == 'win32'"
    assert lock.simplify_marker(both) == ""
    assert lock.simplify_marker(f"python_full_version < '3.11.3' and ({both})") == "python_full_version < '3.11.3'"
    expected = "python_version < '3.12' and sys_platform == 'win32'"
    assert lock.simplify_marker(f"python_version < '3.12' and {windows}") == expected
    with pytest.raises(lock.LockError, match="unsupported marker"):
        lock.simplify_marker("python_version < '3.12' or python_version >= '3.14'")


# --- T47: generating -------------------------------------------------------------------------------------------------


def _release(name: str, version: str, parent: str, constraint: str) -> str:
    """One package as uv writes it: several sources, the constraint file among them, make the note multi-line."""
    digest = hashlib.sha256(f"{name}{version}".encode()).hexdigest()
    note = f"    # via\n    #   -c {constraint}\n    #   {parent}\n" if constraint else f"    # via {parent}\n"
    return f"{name}=={version} \\\n    --hash=sha256:{digest}\n{note}"


class FakeTools:
    """Stands in for uv and Python: records every call and answers with the versions a test sets.

    alpha and beta are direct; delta comes from alpha and gamma from beta.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[list[str], dict[str, str]]] = []
        self.constraints: dict[str, list[str]] = {}
        self.uv_version = lock.SETTINGS["tool"]["version"]
        self.python = "cpython 3 11"
        self.versions = {"alpha": "1.0", "beta": "2.0", "gamma": "3.0", "delta": "4.0"}
        self.after: dict[str, str] = {}  # what the resolver answers once beta 2.1 is asked for
        self.uncapped: dict[str, str] = {}  # like after, but only for a package that nothing holds or prefers
        self.adjust = lambda held: {}  # further versions that follow from the constraints of one resolution
        self.fail = lambda lines, options: ""  # an error message for the constraints and options of one resolution

    def compiles(self) -> list[list[str]]:
        return [command for command, _ in self.calls if command[1:3] == ["pip", "compile"]]

    def __call__(self, command, cwd, env):
        self.calls.append((command, env))
        out, error = "", ""
        if command[1:] == ["--version"]:
            out = f"uv {self.uv_version} (test)"
        elif command[1:2] == ["-I"]:
            out = self.python
        elif command[1:3] == ["pip", "compile"]:
            output = command[command.index("--output-file") + 1]
            constraint = command[command.index("--constraints") + 1]
            held = re.findall(r"^\S+==[^\s;]+", (cwd / constraint).read_text(encoding="utf-8"), re.M)
            preferred = (cwd / output).read_text(encoding="utf-8").split() if (cwd / output).is_file() else []
            self.constraints.setdefault(output, []).append(" ".join(held))
            error = self.fail(held, command)
            versions = dict(self.versions)
            versions.update(line.split("==") for line in preferred)
            versions.update(line.split("==") for line in held)
            if "beta==2.1" in held:
                known = {line.split("==")[0] for line in held + preferred}
                versions.update({name: version for name, version in self.uncapped.items() if name not in known})
                versions.update(self.after)
            versions.update(self.adjust(held))
            names = {line.split("==")[0] for line in held}
            parents = {"alpha": "-r requirements.txt", "beta": "-r requirements.txt", "delta": "alpha", "gamma": "beta"}
            text = "".join(
                _release(name, versions[name], parents[name], constraint if name in names else "") for name in parents
            )
            if not error:
                (cwd / output).write_text(text, encoding="utf-8")
        return subprocess.CompletedProcess(command, 1 if error else 0, out, error)


NO_SOLUTION = "error: No solution found when resolving dependencies"


@pytest.fixture
def tools(monkeypatch) -> FakeTools:
    fake = FakeTools()
    monkeypatch.setattr(lock, "_run", fake)
    monkeypatch.setattr(lock.shutil, "which", lambda name: "uv")
    return fake


@pytest.fixture
def small(tmp_path, tools) -> Path:
    """A tree whose inputs ask for alpha and beta, locked once."""
    root = tmp_path / "small"
    for name in lock.input_files():
        _write(root, name, "alpha>=1\nbeta>=2\n")
    lock.generate(sys.executable, root=root, update=True, now=NOW)
    assert lock.check(root, NOW) == []
    return root


def test_t47_fixed_conditions_reach_every_resolution(small, tools, monkeypatch):
    monkeypatch.setenv("UV_INDEX_URL", "https://packages.example.invalid/simple")
    monkeypatch.setenv("UV_PYTHON_DOWNLOADS", "automatic")
    monkeypatch.setenv("PIP_EXTRA_INDEX_URL", "https://packages.example.invalid/simple")
    tools.calls.clear()
    before = _snapshot(small)
    lock.generate(sys.executable, root=small, now=NOW)
    assert _snapshot(small) == before
    assert _manifest(small)["cutoff"] == CUTOFF
    assert len(tools.compiles()) == len(lock.LISTS)
    for command in tools.compiles():
        options = dict(zip(command, command[1:]))
        assert options["--exclude-newer"] == CUTOFF and options["--default-index"] == "https://pypi.org/simple"
        assert options["--only-binary"] == ":all:" and options["--python-version"] == "3.11"
        assert {"--universal", "--generate-hashes"} <= set(command)
    for command, env in tools.calls:
        assert env["UV_PYTHON_DOWNLOADS"] == "never"
        assert not {"UV_INDEX_URL", "PIP_EXTRA_INDEX_URL"} & set(env)
        if command[1] == "pip":
            assert command[command.index("--python") + 1] == str(Path(sys.executable).resolve())
            assert "--no-python-downloads" in command


def test_t47_groups_are_constrained_by_the_shared_versions_and_tested_on_both_platforms(small, tools):
    for command in tools.compiles():
        output = command[command.index("--output-file") + 1]
        expected = "constraints.txt" if output in (lock.SHARED, lock.GUEST) else lock.SHARED
        assert command[command.index("--constraints") + 1] == expected
    installs = [dict(zip(command, command[1:])) for command, _ in tools.calls if command[1:3] == ["pip", "install"]]
    tested = {(options["--requirements"], options["--python-platform"], options["--python-version"]) for options in installs}
    platforms = (("x86_64-pc-windows-msvc", "3.11"), ("x86_64-unknown-linux-gnu", "3.12"))
    assert tested == {(name, *platform) for name in lock.LISTS for platform in platforms}
    assert all(options["--only-binary"] == ":all:" for options in installs)


@pytest.mark.parametrize("python", ["3.12", "python3.12", "no/such/python.exe"])
def test_t47_a_missing_python_stops_without_a_download(small, tools, python):
    tools.calls.clear()
    before = _snapshot(small)
    with pytest.raises(lock.LockError, match="no Python at"):
        lock.generate(python, root=small, now=NOW)
    assert tools.calls == [] and _snapshot(small) == before


def test_t47_an_unsupported_python_or_another_uv_version_stops(small, tools):
    before = _snapshot(small)
    tools.python = "cpython 3 10"
    with pytest.raises(lock.LockError, match="not CPython 3.11 or later"):
        lock.generate(sys.executable, root=small, now=NOW)
    tools.python, tools.uv_version = "cpython 3 12", "0.0.1"
    with pytest.raises(lock.LockError, match="is required, found uv 0.0.1"):
        lock.generate(sys.executable, root=small, now=NOW)
    assert _snapshot(small) == before


def test_t47_a_regular_update_takes_only_releases_that_are_14_days_old(small):
    before = _snapshot(small)
    with pytest.raises(lock.LockError, match="less than 14 days ago"):
        lock.generate(sys.executable, root=small, update=True, cutoff="2026-12-11T12:00:01Z", now=NOW)
    assert _snapshot(small) == before
    lock.generate(sys.executable, root=small, update=True, cutoff="2026-12-11T12:00:00Z", now=NOW)
    assert _manifest(small)["cutoff"] == "2026-12-11T12:00:00Z"


def test_t47_a_security_exception_moves_only_its_package(small, tools):
    tools.after = {"beta": "2.1"}
    tools.calls.clear()
    tools.constraints.clear()
    moved = lock.generate(sys.executable, root=small, security=[ENTRY], now=NOW)
    assert moved[lock.SHARED] == {"beta": ("2.0", "2.1")}
    # Everything else is held at its old version, and the cut-off time moves for the named package only.
    assert tools.constraints[lock.SHARED] == ["beta==2.1 alpha==1.0 delta==4.0 gamma==3.0"]
    for command in tools.compiles():
        assert command[command.index("--exclude-newer") + 1] == CUTOFF
        assert [command[i + 1] for i, word in enumerate(command) if word == "--exclude-newer-package"] == [
            "beta=2026-12-21T00:00:00Z"
        ]
    manifest = _manifest(small)
    assert manifest["cutoff"] == CUTOFF and manifest["security_exceptions"] == [ENTRY]
    assert lock.check(small, NOW) == []
    # Generating again keeps the exception.
    before = _snapshot(small)
    lock.generate(sys.executable, root=small, now=NOW)
    assert _snapshot(small) == before


def test_t47_a_security_exception_may_move_what_its_package_needs(small, tools):
    tools.after = {"beta": "2.1", "gamma": "3.1"}
    tools.fail = lambda held, options: NO_SOLUTION if "gamma==3.0" in held else ""
    tools.constraints.clear()
    moved = lock.generate(sys.executable, root=small, security=[ENTRY], now=NOW)
    assert moved[lock.SHARED] == {"beta": ("2.0", "2.1"), "gamma": ("3.0", "3.1")}
    assert tools.constraints[lock.SHARED] == [
        "beta==2.1 alpha==1.0 delta==4.0 gamma==3.0",
        "beta==2.1 alpha==1.0 delta==4.0",
    ]


def test_t47_a_security_exception_that_moves_an_unrelated_package_is_refused(small, tools):
    tools.after = {"beta": "2.1", "delta": "4.1"}
    before = _snapshot(small)
    with pytest.raises(lock.LockError, match="would also move unrelated packages: delta$"):
        lock.generate(sys.executable, root=small, security=[ENTRY], now=NOW)
    assert _snapshot(small) == before


def test_t47_a_regular_update_drops_an_exception_it_has_caught_up_with(small, tools):
    tools.after = {"beta": "2.1"}
    lock.generate(sys.executable, root=small, security=[ENTRY], now=NOW)
    lock.generate(sys.executable, root=small, update=True, now=NOW)
    assert _manifest(small)["security_exceptions"] == [ENTRY]  # the regular versions still hold beta 2.0
    tools.versions["beta"] = "2.2"
    lock.generate(sys.executable, root=small, update=True, now=NOW)
    assert _manifest(small)["security_exceptions"] == [] and lock.check(small, NOW) == []


@pytest.mark.parametrize(
    "change",
    [
        {"package": ""},
        {"package": "Beta_X"},
        {"package": "beta\n--index-url"},
        {"package": "beta/x"},
        {"package": "beta-"},
        {"version": "2.1\n"},
        {"version": "2.1+local"},
        {"version": ">=2.1"},
        {"version": ""},
        {"advisory": ""},
        {"advisory": "GHSA-1"},
        {"advisory": "see the changelog"},
        {"date": "2026-12-26"},
        {"date": "20 December"},
        {"date": "2026-12-5"},
        {"reason": "one field too many"},
    ],
)
def test_t47_an_incomplete_security_exception_is_refused(small, tools, change):
    entry = {**ENTRY, **change}
    before = _snapshot(small)
    with pytest.raises(lock.LockError, match="security exception 0"):
        lock.generate(sys.executable, root=small, security=[entry], now=NOW)
    assert _snapshot(small) == before
    _set_manifest(small, security_exceptions=[entry])
    before = _snapshot(small)
    tools.calls.clear()
    for options in ({}, {"update": True}):  # an entry read from the manifest is checked before any tool starts
        with pytest.raises(lock.LockError, match="security exception 0"):
            lock.generate(sys.executable, root=small, now=NOW, **options)
    assert tools.calls == [] and _snapshot(small) == before
    assert any("security exception 0" in problem for problem in lock.check(small, NOW))


@pytest.mark.parametrize("field", lock.EXCEPTION_FIELDS)
def test_t47_a_security_exception_needs_every_field(field):
    entry = {key: value for key, value in ENTRY.items() if key != field}
    assert lock.exception_problems([entry], NOW.date()) == [
        "security exception 0: needs exactly package, version, advisory, date"
    ]


def test_t47_a_recorded_exception_must_match_the_lists(small):
    _set_manifest(small, security_exceptions=[ENTRY])  # the lists still hold beta 2.0
    assert lock.check(small, NOW) == [f"{lock.MANIFEST}: security exception beta is not locked at 2.1"]


def test_t47_security_on_the_command_line_needs_an_advisory(capsys):
    assert lock.main(["--security", "beta==2.1", "--python", sys.executable]) == 1
    assert "--security needs --advisory" in capsys.readouterr().err


def test_t47_generating_again_after_an_exception_keeps_a_version_the_old_release_capped(small, tools):
    # beta 2.0 capped delta at 4.0; beta 2.1 no longer does, and delta 5.0 is older than the cut-off time.
    tools.uncapped = {"delta": "5.0"}
    moved = lock.generate(sys.executable, root=small, security=[ENTRY], now=NOW)
    assert moved[lock.SHARED] == {"beta": ("2.0", "2.1")}
    before = _snapshot(small)
    assert lock.generate(sys.executable, root=small, now=NOW)[lock.SHARED] == {}
    assert _snapshot(small) == before


def test_t47_generating_again_after_an_exception_still_follows_a_changed_input(small, tools):
    lock.generate(sys.executable, root=small, security=[ENTRY], now=NOW)
    _write(small, "requirements.txt", "alpha>=1.5\nbeta>=2\n")
    tools.fail = lambda held, options: NO_SOLUTION if "alpha==1.0" in held else ""
    tools.after = {"alpha": "1.5"}
    assert lock.generate(sys.executable, root=small, now=NOW)[lock.SHARED] == {"alpha": ("1.0", "1.5")}
    assert lock.check(small, NOW) == []


def test_t47_an_update_keeps_an_exception_without_which_there_is_no_solution(small, tools):
    lock.generate(sys.executable, root=small, security=[ENTRY], now=NOW)
    tools.fail = lambda held, options: "" if any(line.startswith("beta==2.1") for line in held) else NO_SOLUTION
    lock.generate(sys.executable, root=small, update=True, now=NOW)
    assert _manifest(small)["security_exceptions"] == [ENTRY] and lock.check(small, NOW) == []


@pytest.mark.parametrize("error", [f"{NO_SOLUTION}: also with the exception", "error: dns error"])
def test_t47_an_update_that_fails_with_the_exceptions_too_stops_with_that_error(small, tools, error):
    lock.generate(sys.executable, root=small, security=[ENTRY], now=NOW)
    before = _snapshot(small)
    tools.fail = lambda held, options: error
    with pytest.raises(lock.LockError, match=re.escape(error)):
        lock.generate(sys.executable, root=small, update=True, now=NOW)
    assert _snapshot(small) == before


def test_t47_another_failure_is_not_taken_for_a_needed_exception(small, tools):
    lock.generate(sys.executable, root=small, security=[ENTRY], now=NOW)
    tools.fail = lambda held, options: "" if "beta==2.1" in held else "error: dns error"
    with pytest.raises(lock.LockError, match="dns error"):
        lock.generate(sys.executable, root=small, update=True, now=NOW)


def test_t47_an_update_drops_only_the_exception_it_has_caught_up_with(small, tools):
    other = {**ENTRY, "package": "gamma", "version": "3.1"}
    lock.generate(sys.executable, root=small, security=[ENTRY, other], now=NOW)
    tools.versions["gamma"] = "3.2"
    lock.generate(sys.executable, root=small, update=True, now=NOW)
    assert _manifest(small)["security_exceptions"] == [ENTRY]


GAMMA = {**ENTRY, "package": "gamma", "version": "3.1"}
DELTA = {**ENTRY, "package": "delta", "version": "4.1"}


def _linked(held, options) -> str:
    """beta and gamma need each other at the same release, and the inputs ask for the next one of beta."""
    return NO_SOLUTION if {"beta==2.1", "gamma==3.1"} & set(held) else ""


@pytest.mark.parametrize("inputs", ["alpha>=1\nbeta==2.2\ngamma==3.2\n", "alpha>=1\nbeta==2.2\n"])
@pytest.mark.parametrize("order", [(ENTRY, GAMMA), (GAMMA, ENTRY)])
def test_t47_an_update_drops_two_linked_exceptions_together(small, tools, inputs, order):
    lock.generate(sys.executable, root=small, security=[ENTRY, GAMMA], now=NOW)
    _set_manifest(small, security_exceptions=list(order))
    for name in lock.input_files():
        _write(small, name, inputs)
    tools.versions.update(beta="2.2", gamma="3.2")
    tools.fail = _linked
    moved = lock.generate(sys.executable, root=small, update=True, now=NOW)
    assert moved[lock.SHARED] == {"beta": ("2.1", "2.2"), "gamma": ("3.1", "3.2")}
    assert _manifest(small)["security_exceptions"] == [] and lock.check(small, NOW) == []


@pytest.mark.parametrize("order", list(itertools.permutations((ENTRY, GAMMA, DELTA))))
def test_t47_an_update_keeps_the_needed_exception_next_to_a_linked_pair(small, tools, order):
    lock.generate(sys.executable, root=small, security=[ENTRY, GAMMA, DELTA], now=NOW)
    _set_manifest(small, security_exceptions=list(order))
    for name in lock.input_files():
        _write(small, name, "alpha>=1\nbeta==2.2\n")
    tools.versions.update(beta="2.2", gamma="3.2")
    tools.fail = _linked
    lock.generate(sys.executable, root=small, update=True, now=NOW)
    assert _manifest(small)["security_exceptions"] == [DELTA]
    assert lock.load_list(small, lock.SHARED)[0]["delta"].version == "4.1" and lock.check(small, NOW) == []


@pytest.mark.parametrize("order", [(ENTRY, GAMMA), (GAMMA, ENTRY)])
def test_t47_the_kept_exceptions_do_not_depend_on_their_order(small, tools, order):
    # Either exception alone also brings the other package to its fixed release.
    lock.generate(sys.executable, root=small, security=[ENTRY, GAMMA], now=NOW)
    _set_manifest(small, security_exceptions=list(order))
    tools.adjust = lambda held: {"beta": "2.1", "gamma": "3.1"} if {"beta==2.1", "gamma==3.1"} & set(held) else {}
    lock.generate(sys.executable, root=small, update=True, now=NOW)
    assert _manifest(small)["security_exceptions"] == [ENTRY]


def test_t47_an_update_never_goes_back_below_a_security_release(small, tools):
    lock.generate(sys.executable, root=small, security=[ENTRY], now=NOW)
    for name in lock.input_files():
        _write(small, name, "alpha>=1\nbeta==2.0\n")
    before = _snapshot(small)
    with pytest.raises(lock.LockError, match="below its security exception: beta 2.0 instead of 2.1"):
        lock.generate(sys.executable, root=small, update=True, now=NOW)
    assert _snapshot(small) == before


@pytest.mark.parametrize("name", [lock.SHARED, lock.GUEST])
@pytest.mark.parametrize("options", [{}, {"security": [GAMMA]}])
def test_t47_a_changed_list_is_never_a_starting_point(small, tools, name, options):
    lock.generate(sys.executable, root=small, security=[ENTRY], now=NOW)
    _write(small, name, _read(small, name).replace("delta==4.0", "delta==3.9"))
    assert lock.check(small, NOW) != []
    before = _snapshot(small)
    tools.calls.clear()
    with pytest.raises(lock.LockError, match=rf"^{re.escape(name)}: .*restore the file from git"):
        lock.generate(sys.executable, root=small, now=NOW, **options)
    assert _snapshot(small) == before and tools.compiles() == []


def test_t47_a_missing_or_unrecorded_list_is_never_a_starting_point(small, tools):
    lock.generate(sys.executable, root=small, security=[ENTRY], now=NOW)
    manifest = _manifest(small)
    _set_manifest(small, outputs={})
    with pytest.raises(lock.LockError, match="restore the file from git"):
        lock.generate(sys.executable, root=small, now=NOW)
    _set_manifest(small, **manifest)
    (small / lock.GUEST).unlink()
    with pytest.raises(lock.LockError, match=rf"^{re.escape(lock.GUEST)}: .*restore the file from git"):
        lock.generate(sys.executable, root=small, now=NOW)


def test_t47_the_error_names_the_packages_that_are_newer_than_the_cutoff(small, tools, monkeypatch):
    # beta 2.1 needs gamma 3.1, which the regular cut-off time hides.
    tools.after = {"beta": "2.1", "gamma": "3.1"}

    def fail(held, options):
        regular = options[options.index("--exclude-newer") + 1] == CUTOFF
        return NO_SOLUTION if "gamma==3.0" in held or (regular and "gamma==3.1" not in held) else ""

    tools.fail = fail
    uploads = {("gamma", "3.1"): "2026-12-19T08:00:00.000000Z"}
    monkeypatch.setattr(
        lock, "fetch_release", lambda *release: {"urls": [{"upload_time_iso_8601": uploads[release]}]}
    )
    before = _snapshot(small)
    with pytest.raises(lock.LockError, match=r'newer than the cut-off time.*--security "gamma==3\.1"'):
        lock.generate(sys.executable, root=small, security=[ENTRY], now=NOW)
    assert _snapshot(small) == before
    # A package that is old enough is not the reason, so the resolver's own error stays.
    uploads["gamma", "3.1"] = "2026-12-01T08:00:00.000000Z"
    with pytest.raises(lock.LockError, match="No solution found"):
        lock.generate(sys.executable, root=small, security=[ENTRY], now=NOW)
    # Naming both, as the error says, works.
    both = [ENTRY, {**ENTRY, "package": "gamma", "version": "3.1"}]
    moved = lock.generate(sys.executable, root=small, security=both, now=NOW)
    assert moved[lock.SHARED] == {"beta": ("2.0", "2.1"), "gamma": ("3.0", "3.1")}


def test_t47_an_unsafe_input_stops_before_the_resolver_starts(small, tools):
    _write(small, "requirements.txt", "--index-url https://packages.example.invalid/simple\nalpha\nbeta\n")
    tools.calls.clear()
    with pytest.raises(lock.LockError, match="not a named release range"):
        lock.generate(sys.executable, root=small, now=NOW)
    assert tools.compiles() == []


# --- T47: online verification with recorded answers --------------------------------------------------------------------


def _recorded(root: Path) -> dict[tuple[str, str], dict]:
    """PyPI answers that publish exactly the locked hashes, in the shape of /pypi/<name>/<version>/json."""
    answers: dict[tuple[str, str], dict] = {}
    for name in lock.LISTS:
        pins = lock.load_list(root, name)[0]
        for pin in pins.values():
            files = [{"digests": {"sha256": digest}, "yanked": False} for digest in pin.hashes]
            empty = {"info": {"requires_dist": []}, "urls": []}
            answers.setdefault((pin.name, pin.version), empty)["urls"] += files
        for pin in pins.values():
            for parent in pin.via:
                if parent in pins:
                    requires = answers[parent, pins[parent].version]["info"]["requires_dist"]
                    # As published: any spelling of the name, extras, ranges and markers.
                    requires.append(f"{pin.name.replace('-', '_').title()}[x]<99999,>=0; extra == 'y'")
    return answers


def test_t47_published_hashes_verify(tree):
    answers = _recorded(tree)
    assert lock.verify(tree, lambda *release: answers[release]) == ([], [])


def test_t47_a_hash_pypi_never_published_fails_although_the_manifest_agrees(tree):
    answers = _recorded(tree)
    digest = _pins(lock.SHARED)["uvloop"].hashes[-1]
    for name in lock.LISTS:
        _write(tree, name, _read(tree, name).replace(digest, "e" * 64))
    _rehash(tree)
    assert lock.check(tree, NOW) == []  # the offline check cannot know
    problems, _ = lock.verify(tree, lambda *release: answers[release])
    version = _pins(lock.SHARED)["uvloop"].version
    assert problems == [f"{lock.SHARED}: PyPI does not publish {'e' * 64} for uvloop {version}"]


def test_t47_a_hash_of_another_release_fails(tree):
    answers = _recorded(tree)
    first, second = _pins(lock.SHARED)["h11"].hashes[0], _pins(lock.SHARED)["idna"].hashes[0]
    for name in lock.LISTS:
        _write(tree, name, _read(tree, name).replace(first, second))
    problems, _ = lock.verify(tree, lambda *release: answers[release])
    assert len(problems) == 1 and f"does not publish {second} for h11 " in problems[0]


def test_t47_a_release_yanked_later_still_verifies(tree):
    answers = _recorded(tree)
    release = ("h11", _pins(lock.SHARED)["h11"].version)
    for item in answers[release]["urls"]:
        item.update(yanked=True, yanked_reason="broken metadata")
    problems, notes = lock.verify(tree, lambda *key: answers[key])
    assert problems == [] and notes == [f"h11 {release[1]} was yanked; plan an update"]


def test_t47_a_release_pypi_does_not_know_fails(tree):
    answers = _recorded(tree)
    release = ("h11", _pins(lock.SHARED)["h11"].version)
    answers[release] = {"urls": []}
    problems, _ = lock.verify(tree, lambda *key: answers[key])
    assert len(problems) == len(_pins(lock.SHARED)["h11"].hashes)


def _add_everywhere(root: Path, **packages: str) -> None:
    """Add packages with the given notes to every list, in a form the offline check accepts."""
    for output in lock.LISTS:
        text = _read(root, output)
        for name, note in packages.items():
            text += f"{name}==1.0 \\\n    --hash=sha256:{hashlib.sha256(name.encode()).hexdigest()}\n    # via {note}\n"
        _write(root, output, text)
    _rehash(root)


def _published(name: str, *requires: str) -> dict:
    files = [{"digests": {"sha256": hashlib.sha256(name.encode()).hexdigest()}, "yanked": False}]
    return {"info": {"requires_dist": list(requires)}, "urls": files}


def test_t47_an_extra_real_package_with_a_forged_note_fails(tree):
    answers = _recorded(tree)
    answers["extra", "1.0"] = _published("extra")
    for output in lock.LISTS:  # a parent that every list holds
        parent = "pytest" if "pytest" in _pins(output) else next(iter(_pins(output)))
        _write(tree, output, _read(tree, output) + f"extra==1.0 \\\n    --hash=sha256:{'0' * 64}\n    # via {parent}\n")
        _write(tree, output, _read(tree, output).replace("0" * 64, hashlib.sha256(b"extra").hexdigest()))
    _rehash(tree)
    problems, _ = lock.verify(tree, lambda *key: answers[key])
    assert len(problems) == len(lock.LISTS)
    assert f"{lock.GUEST}: extra is not required by the parent it names: pytest" in problems


@pytest.mark.parametrize("requires", [None, [], ["other>=1"], ["extra-more>=1"]])
def test_t47_a_parent_must_really_list_the_package(tree, requires):
    answers = _recorded(tree)
    version = _pins(lock.SHARED)["h11"].version
    for name in ("httpcore", "uvicorn", "httpcore2"):
        record = answers[name, _pins(lock.SHARED)[name].version]["info"]
        kept = [item for item in record["requires_dist"] if not item.startswith("H11")]
        record["requires_dist"] = None if requires is None else kept + requires
        if requires is None:
            del record["requires_dist"]
    problems, _ = lock.verify(tree, lambda *key: answers[key])
    parents = ", ".join(_pins(IMAGE)["h11"].via)
    assert version and f"{IMAGE}: h11 is not required by the parent it names: {parents}" in problems


def test_t47_two_extra_packages_that_only_need_each_other_fail(tree):
    answers = _recorded(tree)
    answers["left", "1.0"], answers["right", "1.0"] = _published("left", "right"), _published("right", "left>=1")
    _add_everywhere(tree, left="right", right="left")
    problems, _ = lock.verify(tree, lambda *key: answers[key])
    expected = {("left", "right"), ("right", "left")}
    assert problems == [
        f"{output}: {name} has no confirmed path from a direct requirement: {parent}"
        for output in lock.LISTS
        for name, parent in sorted(expected)
    ]


def test_t47_a_package_that_claims_to_be_a_direct_requirement_fails(tree):
    answers = _recorded(tree)
    answers["extra", "1.0"] = _published("extra")
    for output, (_, sources) in lock.LISTS.items():
        digest = hashlib.sha256(b"extra").hexdigest()
        entry = f"extra==1.0 \\\n    --hash=sha256:{digest}\n    # via -r {sources[0]}\n"
        _write(tree, output, _read(tree, output) + entry)
    problems, _ = lock.verify(tree, lambda *key: answers[key])
    assert f"{IMAGE}: extra is not required by the parent it names: -r requirements.txt" in problems


def test_t47_an_unreachable_index_is_an_error_not_a_pass(tree, monkeypatch):
    def offline(*args, **kwargs):
        raise OSError("unreachable")

    monkeypatch.setattr(lock.urllib.request, "urlopen", offline)
    with pytest.raises(lock.LockError, match="PyPI could not be read"):
        lock.verify(tree)


@pytest.mark.parametrize("code", [404, 500, 503, 429])
def test_t47_answers_of_the_index_with_an_error_status(tree, monkeypatch, code):
    def answer(request, timeout):
        assert request.full_url.startswith("https://pypi.org/pypi/")
        raise urllib.error.HTTPError(request.full_url, code, "error", {}, io.BytesIO())

    monkeypatch.setattr(lock.urllib.request, "urlopen", answer)
    if code == 404:  # an unknown release publishes nothing, so each of its hashes is a problem
        assert lock.fetch_release("h11", "0.0") == {"urls": []}
        missing = [problem for problem in lock.verify(tree)[0] if "PyPI does not publish" in problem]
        assert len(missing) == len({(p.name, p.version, h) for n in lock.LISTS for p in _pins(n).values() for h in p.hashes})
    else:
        with pytest.raises(lock.LockError, match=f"PyPI answered {code} for h11 0.0"):
            lock.fetch_release("h11", "0.0")
