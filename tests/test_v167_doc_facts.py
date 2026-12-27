"""v1.6.7 D16, D17 (T45): what the documents say about retry and recovery is compared with the code."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from app.core.config import Settings
from app.jobs import run_submission
from app.services import operations, run_integrity, run_transitions
from app.ui.routers.worker import STALLED_CAUSES
from app.workers import retry_dispatcher

ROOT = Path(__file__).resolve().parents[1]


def _read(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def _section(name: str, heading: str) -> str:
    """The text below the heading that starts with ``heading``, up to the next heading of the same or a higher level."""
    level = len(heading) - len(heading.lstrip("#"))
    text = _read(name)
    assert text.count(f"\n{heading}") == 1, f"{name} needs one heading {heading!r}"
    body = text.split(f"\n{heading}", 1)[1]
    return re.split(rf"\n#{{1,{level}}} ", body)[0]


def _readme_intro() -> str:
    return _read("README.md").split("\n## ", 1)[0]


def _default(name: str) -> int:
    return Settings.model_fields[name].default


def _config_description(variable: str) -> str:
    rows = [line for line in _read("docs/configuration.md").splitlines() if line.startswith(f"| `{variable}` |")]
    assert len(rows) == 1
    return rows[0].strip("|").split("|")[2]


def _minutes(value) -> int:
    return int(value.total_seconds()) // 60


def _hours(value) -> int:
    return int(value.total_seconds()) // 3600


def test_no_document_calls_the_retry_back_off_exponential():
    listed = subprocess.run(["git", "ls-files", "docs/*.md"], cwd=ROOT, capture_output=True, text=True, check=True)
    documents = {name: _read(name) for name in listed.stdout.split()}
    assert {"docs/architecture.md", "docs/configuration.md", "docs/runbook.md"} <= set(documents)
    documents["README.md"] = _read("README.md")
    assert [name for name, text in documents.items() if "exponential" in text.lower()] == []


def test_the_back_off_is_documented_as_linear_and_dispatched_by_the_poller():
    description = _config_description("WORKER_RETRY_BACKOFF_SECONDS")
    assert "Linear" in description and "times" in description and "poller" in description
    architecture = _section("docs/architecture.md", "### 5. Event Bus")
    assert "linear back-off (`WORKER_RETRY_BACKOFF_SECONDS` times the attempt number)" in architecture
    assert "`app/workers/retry_dispatcher.py`" in architecture and (ROOT / "app/workers/retry_dispatcher.py").is_file()
    assert "carries no right to execute" in architecture


def test_the_retry_numbers_are_those_of_the_code():
    every = f"every {int(retry_dispatcher.POLL_SECONDS)} seconds"
    batch = f"at most {retry_dispatcher.MAX_DISPATCHED} "
    late = f"more than {_hours(run_transitions.MAX_RETRY_DELAY)} hours late"
    for text in (_section("docs/architecture.md", "### 5. Event Bus"), _section("docs/runbook.md", "### 2a.")):
        assert every in text and batch in text and late in text
    runbook = _section("docs/runbook.md", "### 2a.")
    backoff = _default("worker_retry_backoff_seconds")
    assert f"due {backoff} seconds after attempt 1 and {2 * backoff} seconds after attempt 2" in runbook
    assert f"`WORKER_MAX_ATTEMPTS` (default: {_default('worker_max_attempts')})" in runbook


def test_the_runbook_explains_the_list_of_stalled_runs():
    runbook = _section("docs/runbook.md", "### 2a.")
    assert f"the {operations.STALLED_RUNS_SHOWN} that wait longest" in runbook
    assert f"{_minutes(operations.QUEUED_GRACE)} minutes or more past their due time" in runbook
    assert f"claimed more than {_minutes(run_transitions.STALLED_AFTER)} minutes ago" in runbook
    assert f"stalled for more than {_hours(operations.STALLED_RUNS_FAIL_AFTER)} hours" in runbook
    assert "`stalled_runs`" in runbook
    for cause, label in STALLED_CAUSES.items():
        shown = label.split(" | ")[0]
        assert f"| {shown} |" in runbook, f"the runbook has no row for {cause}"
    for action in ("resume", "requeue", "resolve"):
        assert f"/{action}`" in runbook
    for code in (
        run_transitions.RUN_UNDER_REVIEW,
        run_transitions.RUN_NOT_RESUMABLE,
        run_transitions.RUN_NOT_IN_DLQ,
        run_transitions.RUN_SUBMISSION_INCOMPLETE,
        run_transitions.RUN_SUBMISSION_UNVERIFIED,
    ):
        assert f"`{code}`" in runbook


def _commands(section: str, job: str) -> list[list[str]]:
    prefix = f"docker compose exec -T api python -m app.jobs.{job} "
    lines = [line for line in section.splitlines() if line.startswith(prefix)]
    return [re.sub(r"<[^>]+>", "x", line.removeprefix(prefix)).split() for line in lines]


def test_the_runbook_commands_of_run_submission_are_accepted_by_its_parser():
    section = _section("docs/runbook.md", "### 2b.")
    parsed = [run_submission.build_parser().parse_args(words) for words in _commands(section, "run_submission")]
    assert [(args.command, getattr(args, "apply", None)) for args in parsed] == [("list", None), ("confirm", False), ("confirm", True)]
    assert f"`{run_submission.EXIT_NOT_APPLICABLE}` not applicable" in section
    assert f"`{run_submission.EXIT_REFUSED}` input refused" in section
    assert "`run.submission_confirmed`" in section and "without `--apply` changes nothing" in section


def test_the_runbook_commands_of_run_integrity_are_those_of_the_job():
    section = _section("docs/runbook.md", "### 2c.")
    assert [words[:2] for words in _commands(section, "run_integrity")] == [["list"], ["restore"], ["restore", "--apply"]]
    assert "without `--apply` writes nothing" in section
    assert f"`{run_integrity.EVENT_RESTORED}`" in section
    assert f"`{run_integrity.PREVIEW_OUTDATED}`" in section


def test_the_introduction_says_that_the_agent_tools_are_simulated():
    intro = _readme_intro()
    assert "Agent tools are simulated at present" in intro
    assert "production-grade" not in intro.lower()
