"""v1.6.7 D20, D21, D33: the audit, the gates and the local installation use the hash-pinned lists (no network)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import dependency_audit as audit
from scripts import lock_requirements as lock
from scripts import phase_check, release_gate

ROOT = Path(__file__).resolve().parents[1]
CHECK = [sys.executable, "scripts/lock_requirements.py", "--check"]
VERIFY = [sys.executable, "scripts/lock_requirements.py", "--verify"]
INSTALL_GUIDES = ("Makefile", "CONTRIBUTING.md", "docs/development.md", "docs/deployment.md")
RANGE_FILES = {
    "requirements.txt",
    "requirements-otel.txt",
    "requirements-sandbox.txt",
    "requirements-corpus.txt",
    "docker/sandbox-python/requirements.txt",
}


# --- the audit -------------------------------------------------------------------------------------------------------


class PipAudit:
    """Stands in for pip-audit: records every command and the files it names; fails for the files in ``failing``."""

    def __init__(self, failing: tuple[str, ...] = ()) -> None:
        self.failing = failing
        self.commands: list[list[str]] = []
        self.locked: dict[str, str] = {}
        self.ranges: set[str] = set()

    def __call__(self, command, **_):
        assert command[:3] == [sys.executable, "-m", "pip_audit"], command
        self.commands.append(command)
        paths = [Path(command[index + 1]) for index, item in enumerate(command) if item == "--requirement"]
        names = [self._record(path, "--require-hashes" in command) for path in paths]
        return subprocess.CompletedProcess(command, 1 if set(names) & set(self.failing) else 0)

    def _record(self, path: Path, hashed: bool) -> str:
        known = {*lock.LISTS, *RANGE_FILES}
        name = max((name for name in known if path.as_posix().endswith("/" + name)), key=len)
        if hashed:
            self.locked[name] = path.read_text(encoding="utf-8")
        else:
            assert path == ROOT / name
            self.ranges.add(name)
        return name


@pytest.fixture
def run_audit(monkeypatch, tmp_path):
    def run(failing: tuple[str, ...] = (), exceptions: list[dict] | None = None) -> tuple[int, PipAudit]:
        tool = PipAudit(failing)
        path = tmp_path / "exceptions.json"
        path.write_text(json.dumps({"exceptions": exceptions or []}), encoding="utf-8")
        monkeypatch.setattr(audit, "EXCEPTIONS_FILE", path)
        monkeypatch.setattr(audit.subprocess, "run", tool)
        return audit.main(), tool

    return run


def _lists_on_disk() -> set[str]:
    paths = [*(ROOT / "requirements" / "lock").glob("*.txt"), *(ROOT / "docker").rglob("*.lock")]
    return {path.relative_to(ROOT).as_posix() for path in paths}


def test_t49_every_list_and_every_range_file_is_audited_strictly(run_audit):
    code, tool = run_audit()
    assert code == 0
    assert set(tool.locked) == set(lock.LISTS) == _lists_on_disk() and len(tool.locked) == 10
    assert tool.ranges == RANGE_FILES
    for command in tool.commands:
        assert "--strict" in command and "--ignore-vuln" not in command, command
        assert ("--require-hashes" in command) == ("--disable-pip" in command), command


def test_t49_the_audit_sees_the_packages_of_the_other_platform_too(run_audit):
    """pip-audit leaves out a pin whose marker is false on the machine it runs on, without a word."""
    _, tool = run_audit()
    marked = 0
    for name, audited in tool.locked.items():
        pins, problems = lock.load_list(ROOT, name)
        assert problems == []
        marked += sum(1 for pin in pins.values() if pin.marker)
        lines = re.findall(r"^([a-z0-9-]+)==(\S+) \\$", audited, re.M)
        assert dict(lines) == {pin.name: pin.version for pin in pins.values()} and len(lines) == len(pins), name
        assert audited.count("--hash=sha256:") == sum(len(pin.hashes) for pin in pins.values()), name
    assert marked > 0


@pytest.mark.parametrize("name", [*lock.LISTS, "requirements.txt"])
def test_t49_a_finding_in_one_file_fails_the_audit_and_the_others_still_run(run_audit, capsys, name):
    code, tool = run_audit(failing=(name,))
    assert code == 1 and "[FAIL]" in capsys.readouterr().out
    assert set(tool.locked) == set(lock.LISTS) and tool.ranges == RANGE_FILES


@pytest.mark.parametrize("name", [lock.SHARED, lock.GUEST])
def test_t49_a_missing_list_fails_the_audit(run_audit, monkeypatch, tmp_path, capsys, name):
    root = tmp_path / "tree"
    for item in {*lock.LISTS, *RANGE_FILES} - {name}:
        (root / item).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / item, root / item)
    monkeypatch.setattr(audit, "ROOT", root)
    monkeypatch.setattr(sys.modules[__name__], "ROOT", root)
    code, tool = run_audit()
    assert code == 1 and f"[FAIL] {name}: missing" in capsys.readouterr().out
    assert set(tool.locked) == set(lock.LISTS) - {name}


@pytest.mark.parametrize(
    "damage",
    [
        lambda text: text.replace(b"\n", b"\r\n"),
        lambda text: b"",
        lambda text: b"\n".join(line for line in text.split(b"\n") if line.startswith(b"#")) + b"\n",
        lambda text: text.replace(b" ; ", b"; "),
    ],
    ids=["crlf", "empty", "only comments", "marker without a space"],
)
def test_t49_a_damaged_list_fails_the_audit_instead_of_losing_packages(run_audit, monkeypatch, tmp_path, capsys, damage):
    """pip-audit leaves out a pin of another platform without a word, and accepts a file without packages."""
    name = "requirements/lock/image.txt"
    root = tmp_path / "tree"
    for item in {*lock.LISTS, *RANGE_FILES}:
        (root / item).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / item, root / item)
    before = (root / name).read_bytes()
    (root / name).write_bytes(damage(before))
    assert (root / name).read_bytes() != before
    monkeypatch.setattr(audit, "ROOT", root)
    monkeypatch.setattr(sys.modules[__name__], "ROOT", root)
    code, tool = run_audit()
    assert code == 1 and f"[FAIL] {name}: not a generated list" in capsys.readouterr().out
    assert set(tool.locked) == set(lock.LISTS) - {name}


def test_t49_exceptions_reach_every_run_and_an_expired_one_fails(run_audit, capsys):
    entry = {"id": "GHSA-2222-3333-4444", "package": "example", "reason": "no fixed release", "expires": "2999-01-01"}
    code, tool = run_audit(exceptions=[entry])
    assert code == 0 and all(command[-2:] == ["--ignore-vuln", entry["id"]] for command in tool.commands)
    code, tool = run_audit(exceptions=[{**entry, "expires": "2026-01-01"}])
    assert code == 1 and "expired on 2026-01-01" in capsys.readouterr().out
    assert tool.commands and not any("--ignore-vuln" in command for command in tool.commands)


def test_t49_the_audit_script_starts_from_its_path(tmp_path):
    """CI runs it as a file, where only scripts/ is on the import path."""
    code = "import runpy, sys; runpy.run_path(sys.argv[1], run_name='loaded')"
    script = str(ROOT / "scripts" / "dependency_audit.py")
    result = subprocess.run([sys.executable, "-c", code, script], cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


# --- Stage 1 ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("full", [False, True])
def test_t49_stage1_checks_the_lists_before_pytest_and_keeps_every_step(full):
    steps = phase_check.check_steps(["tests/test_x.py"], full=full)
    others = [step for step in steps if step != CHECK]
    assert len(others) == len(steps) - 1
    assert [step[:4] for step in others] == [
        ["ruff", "check", "app", "tests"],
        ["lint-imports"],
        ["git", "diff", "--check"],
        [sys.executable, "scripts/security_check.py"],
        [sys.executable, "-m", "pytest", "-q"],
    ]
    assert steps.index(CHECK) < len(steps) - 1


def _only_the_list_check(monkeypatch, tmp_path) -> Path:
    """A tree with the lists and their script, in which Stage 1 really runs its list step and nothing else."""
    for name in (*lock.LISTS, *lock.input_files(), lock.MANIFEST, "scripts/lock_requirements.py"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, tmp_path / name)
    steps = [step for step in phase_check.check_steps([], full=True) if "scripts/lock_requirements.py" in step]
    monkeypatch.setattr(phase_check, "check_steps", lambda *_: steps)
    return tmp_path


def test_t49_stage1_fails_when_a_list_is_missing(monkeypatch, tmp_path):
    tree = _only_the_list_check(monkeypatch, tmp_path)
    assert phase_check.run_checks([], full=True, cwd=tree) == 0
    (tree / lock.GUEST).unlink()
    assert phase_check.run_checks([], full=True, cwd=tree) == 1


def test_t49_stage1_fails_when_the_tool_is_missing(monkeypatch, tmp_path):
    tree = _only_the_list_check(monkeypatch, tmp_path)
    (tree / "scripts" / "lock_requirements.py").unlink()
    assert phase_check.run_checks([], full=True, cwd=tree) != 0


def test_t49_stage1_stops_before_pytest_when_the_lists_fail(monkeypatch):
    calls: list[list[str]] = []

    def fake_run(command, _cwd):
        calls.append(command)
        return 1 if command == CHECK else 0

    monkeypatch.setattr(phase_check, "_run", fake_run)
    monkeypatch.setattr(phase_check, "guarded_commit", lambda *_: pytest.fail("committed after a failed check"))
    assert phase_check.main(["tests/test_x.py", "--commit", "wip(v1.6.7): P4b x", "--paths", "Makefile"]) == 1
    assert calls[-1] == CHECK


# --- the release gate ------------------------------------------------------------------------------------------------


def test_t49_the_release_gate_checks_and_verifies_the_lists_and_keeps_every_step():
    keys = [step.key for step in release_gate.STEPS]
    assert [key for key in keys if not key.startswith("lock_")] == [
        "version_anchors", "doc_headers", "github_settings", "secret_scan", "ruff", "import_contracts", "diff_check",
        "pytest_full", "docker_build", "docker_ps", "alembic_upgrade", "alembic_current", "alembic_check",
        "fresh_deploy", "browser_e2e",
    ]
    assert keys.index("lock_check") < keys.index("lock_verify") < keys.index("pytest_full")
    commands = {step.key: list(step.cmd) for step in release_gate.select_steps(skip_docker=True, skip_e2e=True)}
    assert commands["lock_check"] == CHECK and commands["lock_verify"] == VERIFY


@pytest.mark.parametrize("key", ["lock_check", "lock_verify"])
@pytest.mark.parametrize("options", [[], ["--keep-going"], ["--skip-docker", "--skip-e2e", "--keep-going"]])
def test_t49_the_release_gate_fails_when_a_list_step_fails(monkeypatch, capsys, key, options):
    ran: list[str] = []

    def fake_step(step):
        ran.append(step.key)
        return release_gate.Result(step, 1 if step.key == key else 0, 0.1)

    monkeypatch.setattr(release_gate, "run_step", fake_step)
    assert release_gate.main(options) == 1
    assert key in ran and ("pytest_full" in ran) == ("--keep-going" in options)
    assert "FAILED" in capsys.readouterr().out


# --- installation ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("guide", INSTALL_GUIDES)
def test_t49_the_guides_install_only_the_lists(guide):
    text = (ROOT / guide).read_text(encoding="utf-8")
    commands = [line.strip() for line in text.splitlines() if re.search(r"\bpip3?\b.*\binstall\b", line)]
    assert commands
    for command in commands:
        match = re.fullmatch(r"python -m pip install --require-hashes --only-binary=:all: -r (\S+)", command)
        assert match and match[1] in lock.LISTS, f"{guide}: {command}"
    assert f"-r {lock.LOCK_DIR}/ci-test.txt" in text


def test_t49_the_developer_guide_explains_how_to_update_the_lists():
    text = (ROOT / "docs" / "development.md").read_text(encoding="utf-8")
    for option in ("--check", "--verify", "--update", "--security", "--advisory", "--python"):
        assert f" {option}" in text, option
    assert lock.MANIFEST in text and f"{lock.MIN_AGE.days} days" in text
    dependabot = next(line for line in text.splitlines() if line.startswith("- **Dependabot**"))
    assert "--update" in dependabot and "--security" in dependabot  # the recorded cut-off excludes a newer release
