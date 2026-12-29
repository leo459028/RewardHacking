"""CI skips its long steps for a change of documents only (docs/testing_guide.md, CI / CD Verification Gate).

``tests/test_v167_lock_adoption.py`` checks the steps of the workflow; this file checks the decision, on real repositories.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import docs_only_change as scope  # noqa: E402

FILE = "100644"


def _git(repo: Path, *args: str) -> str:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    command = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false", "-c", "core.hooksPath=none"]
    return subprocess.run([*command, *args], cwd=repo, env=env, capture_output=True, check=True, text=True, encoding="utf-8").stdout.strip()


def _write(repo: Path, files: dict[str, str | None]) -> None:
    for name, text in files.items():
        path = repo / name
        if text is None:
            path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")


@pytest.fixture()
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _write(root, {"README.md": "a\n", "docs/guide.md": "a\n", "docs/old.md": "a\n", "app/main.py": "x = 1\n", "AGENTS.md": "a\n"})
    (root / "scripts").mkdir()
    shutil.copy(ROOT / "scripts" / "docs_only_change.py", root / "scripts")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    return root


def _pull_request(repo: Path, *commits: dict[str, str | None]) -> None:
    """HEAD becomes the merge that GitHub checks out for a pull request."""
    _git(repo, "checkout", "-q", "-b", "change")
    for files in commits:
        _write(repo, files)
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "change")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge", "change")


def _answer(repo: Path, event: str = "pull_request", before: str = "") -> str:
    env = {**os.environ, "EVENT_NAME": event, "BEFORE_SHA": before}
    command = [sys.executable, "-I", str(ROOT / "scripts" / "docs_only_change.py")]
    result = subprocess.run(command, cwd=repo, env=env, capture_output=True, check=True, text=True, encoding="utf-8")
    assert result.stdout in ("docs_only=true\n", "docs_only=false\n")  # nothing else may reach $GITHUB_OUTPUT
    return result.stdout.strip().split("=")[1]


@pytest.mark.parametrize(
    "files",
    [{"README.md": "b\n"}, {"docs/guide.md": "b\n", "docs/new/page.md": "b\n"}, {"docs/old.md": None}, {"docs/assets/a.png": "x"}],
    ids=["readme", "docs", "deleted", "picture"],
)
def test_a_change_of_documents_is_recognized(repo, files):
    _pull_request(repo, files)
    assert _answer(repo) == "true"


@pytest.mark.parametrize(
    "files",
    [
        {"docs/guide.md": "b\n", "app/main.py": "x = 2\n"},
        {"AGENTS.md": "b\n"},
        {".github/pull_request_template.md": "b\n"},
        {"docs/tool.py": "x = 1\n"},
        {"docs/assets/a.html": "x\n"},
        {"tests/README.md": "b\n"},
        {"app/main.py": None, "docs/main.md": "x = 1\n"},
    ],
    ids=["with code", "agent rules", "template", "program in docs", "page in assets", "elsewhere", "code moved into docs"],
)
def test_any_other_change_runs_every_check(repo, files):
    _pull_request(repo, files)
    assert _answer(repo) == "false"


def test_every_commit_of_the_pull_request_counts(repo):
    _pull_request(repo, {"app/main.py": "x = 2\n"}, {"docs/guide.md": "b\n"})
    assert _answer(repo) == "false"


def test_a_change_on_the_target_branch_is_not_counted(repo):
    _git(repo, "checkout", "-q", "-b", "change")
    _write(repo, {"docs/guide.md": "b\n"})
    _git(repo, "commit", "-q", "-am", "docs")
    _git(repo, "checkout", "-q", "main")
    _write(repo, {"app/main.py": "x = 2\n"})
    _git(repo, "commit", "-q", "-am", "code on main")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge", "change")
    assert _answer(repo) == "true"


def test_a_merge_to_main_is_judged_like_its_pull_request(repo):
    before = _git(repo, "rev-parse", "HEAD")
    _pull_request(repo, {"docs/guide.md": "b\n"})
    assert _answer(repo, "push", before) == "true"


def test_a_push_of_several_steps_runs_every_check(repo):
    before = _git(repo, "rev-parse", "HEAD")
    _write(repo, {"app/main.py": "x = 2\n"})
    _git(repo, "commit", "-q", "-am", "code")
    _write(repo, {"docs/guide.md": "b\n"})
    _git(repo, "commit", "-q", "-am", "docs")
    assert _answer(repo, "push", before) == "false"


@pytest.mark.parametrize("event", ["", "workflow_dispatch", "pull_request"])
def test_an_unknown_situation_runs_every_check(repo, event):
    assert _answer(repo, event) == "false"  # for pull_request: HEAD is not a merge


def test_a_failing_git_runs_every_check(tmp_path):
    env_repo = tmp_path / "none"
    env_repo.mkdir()
    (env_repo / ".git").write_text("gitdir: missing\n", encoding="utf-8")
    assert _answer(env_repo) == "false"


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        ((FILE, FILE, "docs/a.md"), True),
        (("000000", "120000", "docs/a.md"), False),
        ((FILE, "100755", "docs/a.md"), False),
        (("000000", "160000", "docs/a.md"), False),
        ((FILE, FILE, "docs/../app/a.md"), False),
        ((FILE, FILE, "docs/a.md\n"), False),
        ((FILE, FILE, "Docs/a.md"), False),
        ((FILE, FILE, "app/docs/a.md"), False),
    ],
    ids=["document", "link", "executable", "submodule", "parent folder", "line break", "other case", "other folder"],
)
def test_only_regular_files_in_the_documents_count(row, expected):
    assert scope.docs_only([row]) is expected


def test_no_change_runs_every_check():
    assert scope.docs_only([]) is False


def test_the_tests_that_read_documents_are_found():
    found = scope.document_tests(ROOT)
    assert {"tests/test_v164_doc_facts.py", "tests/test_v167_doc_facts.py", "tests/test_v162_housekeeping.py"} <= set(found)
    assert all((ROOT / name).is_file() for name in found)
