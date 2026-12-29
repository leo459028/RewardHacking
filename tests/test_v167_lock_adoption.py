"""v1.6.7 D19, D20, D33: both images and every CI job install only from the hash-pinned lists. No Docker needed."""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import lock_requirements as lock  # noqa: E402

WORKFLOWS = ROOT / ".github" / "workflows"
INSTALL = "python -m pip install --require-hashes --only-binary=:all: -r requirements/lock/{}"
# Every package install of every workflow. A job that is not listed installs nothing.
CI_INSTALLS = {
    ("ci.yml", "test"): INSTALL.format("ci-test.txt"),
    ("ci.yml", "dependencies"): INSTALL.format("audit.txt"),
    ("ci.yml", "migrations"): INSTALL.format("migrations.txt"),
    ("ci.yml", "sandbox"): INSTALL.format("sandbox-host.txt"),
}
CHECK = "python scripts/lock_requirements.py --check"
VERIFY = "python scripts/lock_requirements.py --verify"
# The required checks on GitHub: test, image, dependencies, migrations, sandbox (runc) and sandbox (runsc).
JOBS = ["test", "image", "dependencies", "migrations", "sandbox"]
# The one condition that may skip a check (2026-12-29): a change of documents only, decided by scripts/docs_only_change.py.
FULL_RUN = "steps.scope.outputs.docs_only != 'true'"
DOCUMENT_TESTS = "pytest -q -W error::DeprecationWarning $(python scripts/docs_only_change.py --tests)"
SCOPE_STEP = {
    "name": "Documents only?",
    "id": "scope",
    "env": {"EVENT_NAME": "${{ github.event_name }}", "BEFORE_SHA": "${{ github.event.before }}"},
    "run": 'if git show "HEAD^1:scripts/docs_only_change.py" > "$RUNNER_TEMP/docs_only_change.py"; then\n'
    '  python3 -I "$RUNNER_TEMP/docs_only_change.py" >> "$GITHUB_OUTPUT"\n'
    'else\n  echo "docs_only=false" >> "$GITHUB_OUTPUT"\nfi\n',
}
# The commands of the test job that have a condition; its other steps run for every change. In the other jobs every step
# after the decision has FULL_RUN, except the installation of gVisor and the upload of the report. A step is recognized by
# what it does, never by its name alone.
TEST_CONDITIONS = {
    "pytest -q -W error::DeprecationWarning": FULL_RUN,
    DOCUMENT_TESTS: "steps.scope.outputs.docs_only == 'true'",
    "pytest -m postgres -q -W error::DeprecationWarning": FULL_RUN,
}
GVISOR_CONDITION = f"matrix.runtime == 'runsc' && {FULL_RUN}"
UPLOAD_CONDITION = "always() && steps.cve.outputs.json != ''"
GATES = {
    "test": [
        CHECK,
        "python scripts/bump_version.py --check",
        "ruff check app tests scripts --config pyproject.toml",
        "lint-imports",
        "python scripts/security_check.py",
        "pytest -q -W error::DeprecationWarning",
        DOCUMENT_TESTS,
        "pytest -m postgres -q -W error::DeprecationWarning",
    ],
    "image": [
        "docker build -t rewardhacking:ci .",
        "python scripts/image_content_check.py --image rewardhacking:ci",
        "python scripts/fresh_deploy_check.py --refusal-only --image rewardhacking:ci",
        "docker build -t rewardhacking-sandbox-python:ci docker/sandbox-python",
        "python scripts/image_content_check.py --image rewardhacking-sandbox-python:ci",
    ],
    "dependencies": ["python scripts/dependency_audit.py", VERIFY],
    "migrations": ["alembic upgrade head", "alembic check", "alembic downgrade -1", "alembic upgrade head", "alembic check"],
    "sandbox": ["pytest tests/test_v162_docker_live.py -q -W error::DeprecationWarning"],
}
MAIN_COPY = "COPY requirements/lock/image.txt requirements/lock/image-otel.txt ./"
MAIN_INSTALL = (
    "RUN python -m venv --without-pip /opt/venv && "
    'if [ "$INSTALL_OTEL" = "1" ]; then list=image-otel.txt; else list=image.txt; fi && '
    "python -m pip --python /opt/venv/bin/python install --no-cache-dir --require-hashes --only-binary=:all: "
    '-r "$list"'
)
GUEST_COPY = "COPY requirements.lock /tmp/sandbox-requirements.txt"
GUEST_INSTALL = (
    "RUN python -m pip install --no-cache-dir --require-hashes --only-binary=:all: -r /tmp/sandbox-requirements.txt && "
    "rm /tmp/sandbox-requirements.txt"
)
# Recognized loosely on purpose: whatever looks like an install must then be exactly the expected command.
_INSTALLER = re.compile(
    r"\bpip[\d.]*\b.*\b(?:install|wheel|download)\b|\b(?:uv|uvx|pipx|poetry|pdm|conda|easy_install)\b"
    r"|-m ensurepip\b|\bsetup\.py\b"
)


def _read(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def _workflows() -> dict[str, str]:
    return {path.name: path.read_text(encoding="utf-8") for path in WORKFLOWS.iterdir()}


def _commands(script: str) -> list[str]:
    """The lines of a shell script, with continued lines joined and whitespace normalized."""
    lines = re.sub(r"\\\n", " ", script).splitlines()
    return [" ".join(line.split()) for line in lines if line.strip() and not line.strip().startswith("#")]


def _installs(commands: list[str]) -> list[str]:
    return [command for command in commands if _INSTALLER.search(command)]


def workflow_problems(texts: dict[str, str]) -> list[str]:
    problems = []
    found = {}
    for name, text in texts.items():
        if re.search(r"\bPIP_", text):
            problems.append(f"{name}: a PIP_ variable can change how pip installs")
        if "INSTALL_OTEL" in text:
            problems.append(f"{name}: the images are built with the default list")
        for job_name, job in yaml.safe_load(text)["jobs"].items():
            commands = [command for step in job["steps"] for command in _commands(step.get("run", ""))]
            if installs := _installs(commands):
                found[(name, job_name)] = installs
    if found != {key: [command] for key, command in CI_INSTALLS.items()}:
        problems.append(f"installs: {found}")

    workflow = yaml.safe_load(texts["ci.yml"])
    jobs = workflow["jobs"]
    # YAML 1.1 reads the key `on` as a boolean. A path filter would leave a required check waiting or skipped.
    if workflow[True] != {"push": {"branches": ["main"]}, "pull_request": {"branches": ["main"]}}:
        problems.append("ci.yml: triggers changed")
    # `defaults` could give every step a shell that ignores failures.
    if set(workflow) != {"name", True, "permissions", "jobs"} or workflow["permissions"] != {"contents": "read"}:
        problems.append(f"ci.yml: settings for the whole workflow changed: {list(workflow)}")
    if list(jobs) != JOBS:
        problems.append(f"ci.yml: jobs are {list(jobs)}")
        return problems
    if jobs["sandbox"]["strategy"]["matrix"] != {"runtime": ["runc", "runsc"]}:
        problems.append("ci.yml: the sandbox checks have other names")
    for job_name, job in jobs.items():
        loose = {"name", "if", "continue-on-error", "needs", "permissions", "defaults", "container"}
        if job_name != "sandbox":
            loose.add("strategy")  # a matrix adds its values to the name of the required check
        if extra := loose & set(job):
            problems.append(f"{job_name}: {sorted(extra)} renames, skips or loosens a required check")
        ignored = [step.get("name") for step in job["steps"] if "continue-on-error" in step]
        if ignored != (["Vulnerability report (does not block)"] if job_name == "image" else []):
            problems.append(f"{job_name}: failures are ignored in {ignored}")
        runs = [" ".join(step.get("run", "").split()) for step in job["steps"]]
        gates = [run for run in runs if run in GATES[job_name]]
        if gates != GATES[job_name]:
            problems.append(f"{job_name}: checks are {gates}")
        install = CI_INSTALLS.get(("ci.yml", job_name))
        if install and gates and (install not in runs or runs.index(install) > runs.index(gates[0])):
            problems.append(f"{job_name}: a check runs before the install")
        for step, run in zip(job["steps"], runs):
            if run in (*GATES[job_name], install) and set(step) - {"name", "run", "env", "if"}:
                problems.append(f"{job_name}: {run}: only a plain step cannot be skipped or ignored")
        problems += _condition_problems(job_name, job["steps"])
    return problems


def _expected_condition(job_name: str, step: dict) -> str | None:
    run = " ".join(step.get("run", "").split())
    if job_name == "test":
        return TEST_CONDITIONS.get(run)
    if job_name == "sandbox" and "/usr/local/bin/runsc install" in run and "pytest" not in run:
        return GVISOR_CONDITION
    if job_name == "image" and step.get("uses", "").startswith("actions/upload-artifact@"):
        return UPLOAD_CONDITION
    return FULL_RUN


def _condition_problems(job_name: str, steps: list[dict]) -> list[str]:
    problems = []
    names = [step.get("name") for step in steps]
    if None in names or len(set(names)) != len(names):
        problems.append(f"{job_name}: steps without a name of their own: {names}")
    if steps[1] != SCOPE_STEP or [step.get("id") for step in steps].count("scope") != 1:
        problems.append(f"{job_name}: the decision about documents changed")
    depth = steps[0].get("with")
    if "if" in steps[0] or depth != {"fetch-depth": 0 if job_name == "test" else 2}:
        problems.append(f"{job_name}: the decision needs the target branch, found {depth}")
    for step in steps[2:]:
        if step.get("if") != _expected_condition(job_name, step):
            problems.append(f"{job_name}: {step.get('name')}: the condition is {step.get('if')!r}")
    return problems


def _dockerfile_problems(text: str, copies: list[str], install: str, variables: set[str]) -> list[str]:
    lines = _commands(text)
    problems = []
    listed = [line for line in lines if re.match(r"(?:COPY|ADD)\b", line, re.I) and "requirements" in line]
    if listed != copies:
        problems.append(f"copied lists: {listed}")
    if _installs(lines) != [install]:
        problems.append(f"installs: {_installs(lines)}")
    if set(re.findall(r"\bPIP_\w+", text)) != variables:
        problems.append("a PIP_ variable can change how pip installs")
    return problems


def main_image_problems(text: str) -> list[str]:
    problems = _dockerfile_problems(text, [MAIN_COPY], MAIN_INSTALL, {"PIP_DISABLE_PIP_VERSION_CHECK"})
    if [line for line in _commands(text) if "INSTALL_OTEL" in line and line != MAIN_INSTALL] != ["ARG INSTALL_OTEL=1"]:
        problems.append("the published image installs OpenTelemetry by default")
    return problems


def guest_image_problems(text: str) -> list[str]:
    return _dockerfile_problems(text, [GUEST_COPY], GUEST_INSTALL, {"PIP_DISABLE_PIP_VERSION_CHECK"})


def build_context_problems(ignore: str, dockerfile: str) -> list[str]:
    """The allow list admits exactly what the Dockerfile copies from the build context."""
    lines = [line for line in ignore.splitlines() if line.strip()]
    if lines[0] != "*" or [line for line in lines[1:] if not line.startswith("!")] != ["**/__pycache__", "**/*.pyc"]:
        return ["not an allow list"]
    admitted = sorted(line[1:].rstrip("/") for line in lines if line.startswith("!"))
    copies = [line.split()[1:-1] for line in _commands(dockerfile) if line.startswith("COPY ") and "--from=" not in line]
    copied = sorted({source.rstrip("/") for sources in copies for source in sources})
    return [] if admitted == copied else [f"admitted {admitted}, copied {copied}"]


def _replaced(text: str, old: str, new: str) -> str:
    assert old in text, old
    return text.replace(old, new)


# --- CI ---------------------------------------------------------------------------------------------------------------


def test_every_ci_job_installs_its_own_list_and_keeps_its_checks():
    assert workflow_problems(_workflows()) == []


TEST_INSTALL = CI_INSTALLS[("ci.yml", "test")]


@pytest.mark.parametrize(
    ("old", "new"),
    [
        pytest.param(TEST_INSTALL, TEST_INSTALL.replace("--require-hashes ", ""), id="no hashes"),
        pytest.param(TEST_INSTALL, TEST_INSTALL.replace("--only-binary=:all: ", ""), id="source builds"),
        pytest.param(TEST_INSTALL, TEST_INSTALL + " --no-deps", id="no dependencies"),
        pytest.param(TEST_INSTALL, TEST_INSTALL + " --extra-index-url https://packages.example.invalid", id="index"),
        pytest.param(TEST_INSTALL, TEST_INSTALL + " || true", id="failure ignored"),
        pytest.param(TEST_INSTALL, "pip install -r requirements-dev.txt -r requirements-otel.txt", id="range files"),
        pytest.param("run: lint-imports", "run: pip install httpx && lint-imports", id="unpinned package"),
        pytest.param("run: lint-imports", "run: uv pip install httpx", id="another installer"),
        pytest.param("lock/ci-test.txt", "lock/sandbox-host.txt", id="wrong list for test"),
        pytest.param("lock/sandbox-host.txt", "lock/ci-test.txt", id="wrong list for sandbox"),
        pytest.param("lock/migrations.txt", "lock/image.txt", id="wrong list for migrations"),
        pytest.param("lock/audit.txt", "lock/shared.txt", id="wrong list for dependencies"),
        pytest.param("run: docker build -t rewardhacking:ci .", "run: pip install x", id="install in the image job"),
        pytest.param("  migrations:\n", "  migration:\n", id="job renamed"),
        pytest.param("  migrations:\n", "  migrations:\n    name: Migrations\n", id="check renamed"),
        pytest.param("  migrations:\n", "  migrations:\n    if: false\n", id="job skipped"),
        pytest.param("  migrations:\n", "  migrations:\n    continue-on-error: true\n", id="job ignored"),
        pytest.param("[runc, runsc]", "[runc]", id="matrix check removed"),
        pytest.param('  pull_request:\n    branches: ["main"]\n', '  pull_request:\n    branches: ["main"]\n    paths: [app/**]\n', id="path filter"),
        pytest.param(f"run: {CHECK}", "run: echo skipped", id="offline check removed"),
        pytest.param(f"run: {VERIFY}", f"run: {CHECK}", id="online check removed"),
        pytest.param(f"run: {VERIFY}", f"continue-on-error: true\n        run: {VERIFY}", id="online check ignored"),
        pytest.param(f"run: {CHECK}", f"if: github.event_name == 'push'\n        run: {CHECK}", id="offline check skipped"),
        pytest.param("run: python scripts/dependency_audit.py", "run: echo skipped", id="audit removed"),
        pytest.param("  migrations:\n", "  migrations:\n    strategy:\n      matrix:\n        python: ['3.12']\n", id="matrix renames a check"),
        pytest.param("  migrations:\n", "  migrations:\n    container: python:3.13\n", id="other environment"),
        pytest.param("permissions:\n", "defaults:\n  run:\n    shell: bash -c 'bash {0} || true'\n\npermissions:\n", id="shell ignores failures"),
        pytest.param("contents: read", "contents: write", id="more permissions"),
        pytest.param("      - name: Third-party notices are in both images\n", "      - name: Third-party notices are in both images\n        continue-on-error: true\n", id="image check ignored"),
        pytest.param("        run: python scripts/security_check.py", f"        if: {FULL_RUN}\n        run: python scripts/security_check.py", id="secret scan skipped for documents"),
        pytest.param(f"if: {FULL_RUN}\n        run: pytest -q", "if: github.event_name == 'push'\n        run: pytest -q", id="suite skipped by another condition"),
        pytest.param(f"if: {FULL_RUN}\n        run: pytest -q", f"if: {FULL_RUN} && false\n        run: pytest -q", id="wider condition"),
        pytest.param(DOCUMENT_TESTS, "echo skipped", id="document tests removed"),
        pytest.param(f"- name: Audit Python dependencies\n        if: {FULL_RUN}", f"- name: Upload the vulnerability report\n        if: {UPLOAD_CONDITION}", id="audit named like the upload"),
        pytest.param("- name: Security & Secret Scan\n", "- name: Document tests\n        if: steps.scope.outputs.docs_only == 'true'\n", id="secret scan named like the document tests"),
        pytest.param(f"- name: Test\n        if: {FULL_RUN}", "- name: Document tests\n        if: steps.scope.outputs.docs_only == 'true'", id="suite named like the document tests"),
        pytest.param(f"- name: Real Docker conformance\n        if: {FULL_RUN}", f"- name: Install gVisor\n        if: {GVISOR_CONDITION}", id="conformance named like the installation"),
        pytest.param("- name: Whitespace check\n", "- name: Whitespace check\n        if: false\n", id="whitespace check skipped"),
        pytest.param("if: steps.scope.outputs.docs_only == 'true'", "if: false", id="document tests skipped"),
        pytest.param('"HEAD^1:scripts/docs_only_change.py"', '"HEAD:scripts/docs_only_change.py"', id="decision by the pull request"),
        pytest.param('echo "docs_only=false"', 'echo "docs_only=true"', id="no script means documents"),
        pytest.param("permissions:\n", 'env:\n  PIP_NO_DEPS: "1"\n\npermissions:\n', id="pip variable"),
    ],
)
def test_a_changed_ci_workflow_is_caught(old, new):
    texts = _workflows()
    texts["ci.yml"] = _replaced(texts["ci.yml"], old, new)
    assert workflow_problems(texts)


@pytest.mark.parametrize("name", ["release-image.yml", "dependabot-auto-merge.yml"])
def test_an_install_in_another_workflow_is_caught(name):
    texts = _workflows()
    texts[name] += "\n      - name: More tools\n        run: |\n          python3 -m pip \\\n            install httpx\n"
    assert workflow_problems(texts)


def test_a_release_without_opentelemetry_is_caught():
    texts = _workflows()
    texts["release-image.yml"] += "\n# build-args: INSTALL_OTEL=0\n"
    assert workflow_problems(texts)


# --- images -----------------------------------------------------------------------------------------------------------


def test_the_application_image_installs_one_locked_list():
    assert main_image_problems(_read("Dockerfile")) == []


@pytest.mark.parametrize(
    ("old", "new"),
    [
        pytest.param("--require-hashes ", "", id="no hashes"),
        pytest.param("--only-binary=:all: ", "", id="source builds"),
        pytest.param("--require-hashes ", "--require-hashes --no-deps ", id="no dependencies"),
        pytest.param('-r "$list"', "-r requirements.txt", id="range file"),
        pytest.param('-r "$list"', '-r "$list" httpx', id="unpinned package"),
        pytest.param("list=image-otel.txt; else list=image.txt", "list=image.txt; else list=image-otel.txt", id="swapped"),
        pytest.param("list=image.txt", "list=migrations.txt", id="wrong list"),
        pytest.param("COPY requirements/lock/image.txt ", "COPY requirements.txt requirements/lock/image.txt ", id="range copied"),
        pytest.param("ARG INSTALL_OTEL=1", "ARG INSTALL_OTEL=0", id="other default"),
        pytest.param("USER 10001:10001", "RUN pip install httpx\nUSER 10001:10001", id="second install"),
        pytest.param("ENV APP_ENV=prod", "ENV APP_ENV=prod PIP_NO_DEPS=1", id="pip variable"),
    ],
)
def test_a_changed_application_image_is_caught(old, new):
    assert main_image_problems(_replaced(_read("Dockerfile"), old, new))


def test_the_guest_image_installs_its_own_locked_list():
    assert guest_image_problems(_read("docker/sandbox-python/Dockerfile")) == []


@pytest.mark.parametrize(
    ("old", "new"),
    [
        pytest.param("--require-hashes ", "", id="no hashes"),
        pytest.param("--only-binary=:all: ", "", id="source builds"),
        pytest.param("--require-hashes ", "--require-hashes --no-deps ", id="no dependencies"),
        pytest.param("COPY requirements.lock ", "COPY requirements.txt ", id="range file"),
        pytest.param("COPY requirements.lock ", "COPY requirements.txt /tmp/\nCOPY requirements.lock ", id="range copied"),
        pytest.param("USER 65534:65534", "RUN pip install httpx\nUSER 65534:65534", id="second install"),
    ],
)
def test_a_changed_guest_image_is_caught(old, new):
    assert guest_image_problems(_replaced(_read("docker/sandbox-python/Dockerfile"), old, new))


def test_the_build_context_holds_only_what_the_image_copies():
    assert build_context_problems(_read(".dockerignore"), _read("Dockerfile")) == []


@pytest.mark.parametrize("line", ["!requirements/", "!requirements/lock/", "!requirements.txt", "!requirements/lock/ci-test.txt", "!docs/"])
def test_a_wider_build_context_is_caught(line):
    ignore = _replaced(_read(".dockerignore"), "!README.md\n", f"!README.md\n{line}\n")
    assert build_context_problems(ignore, _read("Dockerfile"))


# --- what the lists hold ---------------------------------------------------------------------------------------------


def test_the_installed_lists_are_generated_from_the_right_ranges():
    expected = {
        "image.txt": {"requirements.txt", "requirements-sandbox.txt"},
        "image-otel.txt": {"requirements.txt", "requirements-sandbox.txt", "requirements-otel.txt"},
        "migrations.txt": {"requirements.txt"},
        "ci-test.txt": {"requirements-dev.txt", "requirements-otel.txt"},
        "sandbox-host.txt": {"requirements-dev.txt", "requirements-sandbox.txt"},
        "audit.txt": {"requirements/lock/inputs/audit.in"},
    }
    assert {name: set(lock.LISTS[f"{lock.LOCK_DIR}/{name}"][1]) for name in expected} == expected


def test_the_guest_image_holds_only_pytest_and_coverage_and_what_they_need():
    pins, problems = lock.load_list(ROOT, lock.GUEST)
    direct = {name for name, pin in pins.items() if any(parent.startswith("-r ") for parent in pin.via)}
    assert problems == [] and direct == {"pytest", "coverage"}
    assert set(pins) == lock.dependency_closure(pins, direct)


@pytest.mark.parametrize("name", ["ci-test.txt", "audit.txt"])
def test_the_jobs_that_check_the_lists_install_what_the_script_imports(name):
    pins, problems = lock.load_list(ROOT, f"{lock.LOCK_DIR}/{name}")
    assert problems == [] and "packaging" in pins
