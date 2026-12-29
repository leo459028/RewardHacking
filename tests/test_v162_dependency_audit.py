"""v1.6.2 P5: the pull-request dependency audit (no network: pip-audit itself is not run here)."""

from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path

import pytest
import yaml

from scripts import dependency_audit as audit
from scripts import lock_requirements as lock

ROOT = Path(__file__).resolve().parents[1]

TODAY = date(2026, 11, 19)
VALID = {"id": "GHSA-aaaa-bbbb-cccc", "package": "example", "reason": "no fixed release yet", "expires": "2026-12-31"}


def _ci() -> dict:
    return yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))["jobs"]


def test_a_valid_exception_is_ignored_until_it_expires():
    result = audit.load_exceptions({"exceptions": [VALID]}, TODAY)
    assert result.ids == ("GHSA-aaaa-bbbb-cccc",) and result.problems == ()


def test_an_expired_exception_fails():
    result = audit.load_exceptions({"exceptions": [{**VALID, "expires": "2026-11-18"}]}, TODAY)
    assert result.ids == () and "expired on 2026-11-18" in result.problems[0]


@pytest.mark.parametrize("field", ["id", "package", "reason", "expires"])
def test_an_exception_without_every_field_fails(field):
    result = audit.load_exceptions({"exceptions": [{**VALID, field: " "}]}, TODAY)
    assert result.ids == () and field in result.problems[0]


def test_an_exception_with_a_bad_date_fails():
    result = audit.load_exceptions({"exceptions": [{**VALID, "expires": "next year"}]}, TODAY)
    assert result.ids == () and "YYYY-MM-DD" in result.problems[0]


@pytest.mark.parametrize("locked", [False, True])
def test_the_command_is_strict_and_passes_only_accepted_ids(locked):
    command = audit.audit_command(("requirements.txt",), ("GHSA-aaaa-bbbb-cccc",), locked=locked)
    assert command[1:4] == ["-m", "pip_audit", "--strict"]
    assert command[command.index("--ignore-vuln") + 1] == "GHSA-aaaa-bbbb-cccc" and command.count("--ignore-vuln") == 1


def test_both_images_and_every_runtime_requirement_are_audited():
    audited = {name for _, files in audit.DEPENDENCY_SETS for name in files}
    assert audited == {
        "requirements.txt",
        "requirements-otel.txt",
        "requirements-sandbox.txt",
        "docker/sandbox-python/requirements.txt",
        "requirements-corpus.txt",  # v1.6.5 Q2: developer-only, audited too
    }
    # v1.6.7 D20: and every hash-pinned list (tests/test_v167_lock_tools.py runs the script over them).
    assert [name for _, name in audit.LOCKED_SETS] == list(lock.LISTS)


def test_the_exceptions_file_starts_empty_and_is_valid():
    data = json.loads(audit.EXCEPTIONS_FILE.read_text(encoding="utf-8"))
    assert audit.load_exceptions(data, date.today()).problems == ()


def test_the_sandbox_image_installs_its_audited_pins():
    pins = (ROOT / "docker" / "sandbox-python" / "requirements.txt").read_text(encoding="utf-8")
    assert re.findall(r"^([a-z0-9-]+)==[\d.]+$", pins, re.M) == ["pytest", "coverage"]
    # v1.6.7 D19: the image installs the complete list, in which only these two are direct.
    locked, problems = lock.load_list(ROOT, lock.GUEST)
    direct = {name: pin.version for name, pin in locked.items() if "-r docker/sandbox-python/requirements.txt" in pin.via}
    assert problems == [] and direct == dict(re.findall(r"^([a-z0-9-]+)==([\d.]+)$", pins, re.M))
    assert set(locked) > set(direct) and all(pin.hashes for pin in locked.values())
    dockerfile = (ROOT / "docker" / "sandbox-python" / "Dockerfile").read_text(encoding="utf-8")
    assert not re.search(r"pip install[^\n]*\b(pytest|coverage)==", dockerfile)


def test_ci_blocks_on_python_advisories_and_only_reports_os_packages():
    jobs = _ci()
    steps = jobs["dependencies"]["steps"]
    # v1.6.7 D20, D33: pip-audit comes from its own list, and the lists are compared with PyPI in the same job.
    # The first command decides whether the change is of documents only; it is the one condition a step may have.
    assert steps[1]["id"] == "scope" and "if" not in steps[1]
    commands = [step["run"].strip() for step in steps[2:] if "run" in step]
    assert commands[0] == "python -m pip install --require-hashes --only-binary=:all: -r requirements/lock/audit.txt"
    assert {"python scripts/dependency_audit.py", "python scripts/lock_requirements.py --verify"} <= set(commands[1:])
    assert not [step for step in (jobs["dependencies"], *steps) if "continue-on-error" in step]
    assert "if" not in jobs["dependencies"] and "if" not in steps[0]
    assert {step.get("if") for step in steps[2:]} == {"steps.scope.outputs.docs_only != 'true'"}
    report = next(step for step in jobs["image"]["steps"] if "scan-action" in step.get("uses", ""))
    assert report["continue-on-error"] is True and report["with"]["fail-build"] is False


def test_the_unused_json_package_stays_out():
    """v1.6.6: orjson was listed but never used, and no release without published advisories existed (2026-12-24)."""
    for name in ("requirements.txt", "requirements-dev.txt", "pyproject.toml"):
        assert "orjson" not in (ROOT / name).read_text(encoding="utf-8"), name
    sources = [path.read_text(encoding="utf-8") for path in (ROOT / "app").rglob("*.py")]
    assert not [text for text in sources if re.search(r"\borjson\b|ORJSONResponse", text)]
