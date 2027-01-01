"""v1.6.9 P1: the Anthropic key rule, findings without content and the secret check of the pre-commit hook.

Every fake secret is assembled at run time: a complete one in this file would be reported by the scan itself.
"""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from app.services.evaluation import detectors

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str, path: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


security_check = _load("security_check_v169", "scripts/security_check.py")
pre_commit = _load("pre_commit_v169", "scripts/git-hooks/pre_commit.py")

RULE = "Anthropic API Key"
PREFIX = "sk-" + "ant-"
TAIL = "api03-" + "Zq7_Xw9-Lm4" + "Kd8_Rt2-Vb6" + "Yh5_Nc3"
KEY = PREFIX + TAIL
LINE = f"ANTHROPIC_API_KEY={KEY}\n"
REVIEWED_LINE = 'key = b"' + "-----BEGIN " + "RSA PRIVATE KEY-----" + '\\n"'
NAMES = ["notes.txt", "my notes.txt", "設定 é.txt"]


def assert_no_fragment(output: str) -> None:
    assert [TAIL[i : i + 6] for i in range(len(TAIL) - 5) if TAIL[i : i + 6] in output] == []


class Repo:
    """A throwaway repository that ignores the developer's own git settings."""

    def __init__(self, path: Path, env: dict[str, str]):
        self.path, self.env = path, env

    def run(self, *cmd: str, cwd: Path | None = None, **env: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            cmd, cwd=cwd or self.path, env={**self.env, **env}, capture_output=True, text=True, encoding="utf-8", errors="replace"
        )

    def git(self, *args: str) -> str:
        result = self.run("git", *args)
        assert result.returncode == 0, result.stderr
        return result.stdout

    def write(self, name: str, text: str | bytes) -> None:
        target = self.path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text if isinstance(text, bytes) else text.encode("utf-8"))
        self.git("add", "--", name)

    def commit_unchecked(self) -> None:
        self.git("-c", f"core.hooksPath={self.path / 'no-hooks'}", "commit", "-q", "-m", "seed")

    def commit(self, *, cwd: Path | None = None) -> tuple[int, str]:
        result = self.run("git", "commit", "-q", "-m", "change", cwd=cwd)
        return result.returncode, result.stdout + result.stderr

    def scan(self, **env: str) -> tuple[int, str]:
        result = self.run(sys.executable, str(ROOT / "scripts" / "security_check.py"), **{"PYTHONIOENCODING": "utf-8", **env})
        return result.returncode, result.stdout + result.stderr


@pytest.fixture
def repo(tmp_path) -> Repo:
    config = tmp_path / "gitconfig"
    config.write_text("[user]\n\tname = Test\n\temail = test@example.com\n[core]\n\tautocrlf = false\n", encoding="utf-8")
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    env |= {"GIT_CONFIG_GLOBAL": str(config), "GIT_CONFIG_NOSYSTEM": "1", "PYTHONIOENCODING": "utf-8"}
    path = tmp_path / "repo"
    path.mkdir()
    made = Repo(path, env)
    made.git("init", "-q")
    made.git("config", "core.hooksPath", (ROOT / "scripts" / "git-hooks").as_posix())
    return made


def _copy_scripts(target: Path, *, rules: bool = True) -> None:
    shutil.copytree(ROOT / "scripts" / "git-hooks", target / "scripts" / "git-hooks", ignore=shutil.ignore_patterns("__pycache__"))
    if rules:
        shutil.copy2(ROOT / "scripts" / "security_check.py", target / "scripts" / "security_check.py")


# ---------------------------------------------------------------------------
# D1 the rule
# ---------------------------------------------------------------------------


def test_the_rule_matches_a_key():
    assert security_check.line_findings(LINE) == [RULE]
    assert security_check.line_findings(LINE.strip() + "  # mock dummy") == [RULE]


@pytest.mark.parametrize("text", [PREFIX + "...", PREFIX + "a" * 19, PREFIX + "<your key here, 20 characters or more>", "ANTHROPIC_API_KEY="])
def test_short_values_and_documentation_are_not_reported(text):
    assert security_check.line_findings(text) == []


def test_the_openai_rule_is_not_widened():
    patterns = {name: pattern for pattern, name in security_check.SECRET_PATTERNS}
    assert patterns["OpenAI API Key"] == "sk-" + "[a-zA-Z0-9]{20,}"
    assert patterns[RULE] == PREFIX + "[A-Za-z0-9_-]{20,}"


# ---------------------------------------------------------------------------
# D2 the scan names the place and the rule, never the content
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", NAMES)
def test_working_tree_scan_reports_the_place_only(repo, name):
    repo.write(name, "first\n" + LINE)
    repo.commit_unchecked()
    code, output = repo.scan()
    assert code == 1
    assert f"[{name}:2] Possible {RULE}\n" in output
    assert_no_fragment(output)


@pytest.mark.parametrize("name", NAMES)
def test_history_scan_reports_a_deleted_key(repo, name):
    repo.write(name, "first\n" + LINE)
    repo.commit_unchecked()
    sha = repo.git("rev-parse", "HEAD")[:8]
    repo.git("rm", "-q", "--", name)
    repo.commit_unchecked()
    code, output = repo.scan()
    assert code == 1
    assert re.findall(r"^  - (.*)$", output, re.M) == [f"[Commit {sha}, {name}:2] Possible {RULE}"]
    assert_no_fragment(output)


def test_a_password_finding_shows_no_content(repo):
    value = "hunter-" + "value-77"
    repo.write("a.py", "pass" + f'word = "{value}"\n')
    repo.commit_unchecked()
    code, output = repo.scan()
    assert code == 1 and output.count(security_check.PASSWORD_RULE) == 2
    assert value not in output


def test_a_console_that_cannot_print_the_file_name_does_not_stop_the_scan(repo):
    repo.write("設定.txt", LINE)
    repo.commit_unchecked()
    code, output = repo.scan(PYTHONIOENCODING="ascii")
    assert code == 1 and output.count(RULE) == 2 and "Traceback" not in output


def test_a_file_name_that_holds_a_key_is_withheld(repo):
    repo.write(f"{KEY}.txt", LINE)
    repo.commit_unchecked()
    code, output = repo.scan()
    assert code == 1 and output.count(RULE) == 3  # history, name and content
    assert f"[(file name withheld)] Possible {RULE} in the file name\n" in output
    assert_no_fragment(output)


@pytest.mark.parametrize("suffix", [".txt", ".png"])
def test_a_key_in_a_file_name_is_refused_and_reported(repo, suffix):
    repo.write(f"sub/{KEY}{suffix}", "clean\n")
    code, output = repo.commit()
    assert code != 0 and f"  (file name withheld): {RULE} (in the file name)\n" in output
    assert_no_fragment(output)
    repo.commit_unchecked()
    code, output = repo.scan()
    assert code == 1 and output.count(RULE) == 1
    assert_no_fragment(output)


def test_a_rename_to_a_key_is_refused(repo):
    repo.write("a.txt", "clean\n")
    repo.commit_unchecked()
    repo.git("mv", "a.txt", f"{KEY}.txt")
    code, output = repo.commit()
    assert code != 0 and RULE in output
    assert_no_fragment(output)


def test_the_forbidden_path_list_withholds_a_key(repo):
    repo.write(f"docs/plan/{KEY}.md", "clean\n")
    repo.write("docs/plan/other.md", "clean\n")
    code, output = repo.commit()
    assert code != 0 and "must never be committed" in output
    assert "  (file name withheld)\n" in output and "  docs/plan/other.md\n" in output
    assert_no_fragment(output)


def test_a_name_that_is_not_valid_utf8_is_still_checked():
    name = "\udcff" + KEY
    assert security_check.line_findings(name) == [RULE]
    assert security_check.shown_path(name) == "(file name withheld)"


@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16-be"])
def test_a_key_in_a_utf16_file_is_found(repo, encoding):
    """PowerShell 5.1 ``>`` writes UTF-16 with a byte order mark."""
    repo.write("a.txt", ("\ufefffirst\r\n" + LINE.strip() + "\r\n").encode(encoding))
    code, output = repo.commit()
    assert code != 0 and f"  a.txt: {RULE}\n" in output
    assert_no_fragment(output.replace("\0", ""))
    repo.commit_unchecked()
    code, output = repo.scan()
    assert code == 1 and f"[a.txt:2] Possible {RULE}\n" in output
    assert_no_fragment(output.replace("\0", ""))


@pytest.mark.parametrize("value", ["true", "false"])
def test_history_scan_includes_the_root_commit(repo, value):
    repo.git("config", "log.showRoot", value)
    repo.write("a.txt", LINE)
    repo.commit_unchecked()
    sha = repo.git("rev-parse", "HEAD")[:8]
    assert f"[Commit {sha}, a.txt:1] Possible {RULE}\n" in repo.scan()[1]


@pytest.mark.parametrize("check", ["check_git_history", "check_working_tree"])
def test_an_error_message_does_not_echo_content(repo, monkeypatch, check):
    repo.write("a.txt", LINE)
    repo.commit_unchecked()
    monkeypatch.chdir(repo.path)

    def fail(*args, **kwargs):
        raise ValueError(KEY)

    monkeypatch.setattr(security_check.subprocess, "run", fail)
    findings = getattr(security_check, check)()
    assert len(findings) == 1 and "ValueError" in findings[0]
    assert_no_fragment(findings[0])


def test_a_tracked_file_that_cannot_be_read_is_a_finding(repo, monkeypatch):
    repo.write("a.txt", "fine\n")
    repo.write("b.txt", LINE)
    repo.commit_unchecked()
    monkeypatch.chdir(repo.path)
    read = Path.read_bytes

    def locked(self):
        if self.name == "a.txt":
            raise PermissionError(KEY)
        return read(self)

    monkeypatch.setattr(Path, "read_bytes", locked)
    findings = security_check.check_working_tree()
    assert findings == ["[a.txt] could not be read (PermissionError), so it was not checked", f"[b.txt:1] Possible {RULE}"]


@pytest.mark.parametrize("check", ["check_git_history", "check_working_tree"])
def test_a_failing_git_command_is_a_finding(tmp_path, monkeypatch, check):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "missing"))
    findings = getattr(security_check, check)()
    assert len(findings) == 1 and "failed with exit code 128" in findings[0]


# ---------------------------------------------------------------------------
# D3 the pre-commit hook, run by git itself
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", NAMES)
def test_hook_refuses_an_added_key(repo, name):
    repo.write(name, "first\n" + LINE)
    code, output = repo.commit()
    assert code != 0
    assert f"  {name}: {RULE}\n" in output
    assert_no_fragment(output)
    assert repo.run("git", "rev-parse", "--verify", "HEAD").returncode != 0


def test_hook_accepts_a_clean_commit(repo):
    repo.write("a.txt", f"set ANTHROPIC_API_KEY={PREFIX}...\n")
    assert repo.commit() == (0, "")


def test_hook_ignores_unchanged_and_removed_lines(repo):
    repo.write("a.txt", "first\n" + LINE + "last\n")
    repo.commit_unchecked()
    repo.write("a.txt", "changed\n" + LINE + "changed\n")
    assert repo.commit() == (0, "")
    repo.write("a.txt", "changed\nchanged\n")
    assert repo.commit() == (0, "")


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("++ " + LINE, id="looks like a file header"),
        pytest.param("first\r" + LINE, id="after a bare carriage return"),
        pytest.param(LINE.strip() + "  \n", id="whitespace error, which git would print"),
        pytest.param("\0\n" + LINE, id="binary"),
        pytest.param(LINE.strip(), id="no newline at the end"),
    ],
)
def test_no_form_of_an_added_line_is_missed(repo, text):
    """A binary file is left out of the history scan only: every old image in the patch made it four times slower."""
    repo.write("a.txt", text)
    code, output = repo.commit()
    assert code != 0 and f"  a.txt: {RULE}\n" in output
    assert_no_fragment(output)
    repo.commit_unchecked()
    code, output = repo.scan()
    assert code == 1 and re.search(rf"^  - \[a\.txt:\d+\] Possible {RULE}$", output, re.M)
    assert ("[Commit " in output) == ("\0" not in text)
    assert_no_fragment(output)


@pytest.mark.parametrize(
    "setting",
    [("diff.noprefix", "true"), ("diff.mnemonicPrefix", "true"), ("color.ui", "always"), ("diff.external", "true"), ("format.pretty", "oneline")],
    ids=lambda setting: setting[0],
)
def test_personal_git_settings_do_not_change_the_result(repo, setting):
    repo.git("config", *setting)
    repo.write("b/a.txt", LINE)
    code, output = repo.commit()
    assert code != 0 and f"  b/a.txt: {RULE}\n" in output
    repo.commit_unchecked()
    sha = repo.git("rev-parse", "HEAD")[:8]
    assert f"[Commit {sha}, b/a.txt:1] Possible {RULE}\n" in repo.scan()[1]


def test_hook_and_scan_agree_on_reviewed_fixture_lines(repo):
    repo.write("a.py", f"    {REVIEWED_LINE}\n")
    assert repo.commit() == (0, "")
    assert repo.scan()[0] == 0
    repo.write("a.py", f"    {REVIEWED_LINE}  # changed\n")
    code, output = repo.commit()
    assert code != 0 and "  a.py: Private Key\n" in output


def test_hook_leaves_the_guessing_password_rule_to_the_scan(repo):
    repo.write("a.py", "pass" + 'word = "hunter-' + 'value-77"\n')
    assert repo.commit() == (0, "")
    assert repo.scan()[0] == 1


def test_whitespace_problems_are_listed_without_the_line(repo):
    value = "hunter-" + "value-77"
    line = "pass" + f'word = "{value}"'
    repo.write("my notes.py", f"first\n{line}  \n")
    repo.write("b.py", f"{line}:3: trailing whitespace.  ")  # looks like git's own line, and has no newline
    repo.write("c.py", "x = 1\n\n\n")
    repo.write("設定.py", "<<<<<<< ours\n")
    code, output = repo.commit()
    assert code != 0 and "fix the whitespace problems listed above" in output
    assert "  my notes.py:2: trailing whitespace.\n" in output
    assert "  b.py:1: trailing whitespace.\n" in output
    assert "  c.py:2: new blank line at EOF.\n" in output
    assert "  設定.py:1: leftover conflict marker\n" in output
    assert value not in output and "password" not in output


def test_a_whitespace_problem_that_cannot_be_named_still_refuses(repo):
    repo.write("+a.py", "x = 1  \n")
    code, output = repo.commit()
    assert code != 0 and "(a file whose name cannot be shown)" in output and "x = 1" not in output


def test_hook_works_from_a_subdirectory_with_a_relative_hooks_path(repo):
    _copy_scripts(repo.path)
    repo.git("config", "core.hooksPath", "scripts/git-hooks")
    repo.write("sub/a.txt", LINE)
    code, output = repo.commit(cwd=repo.path / "sub")
    assert code != 0 and f"  sub/a.txt: {RULE}\n" in output


def test_hook_works_in_a_worktree_with_a_hooks_path_in_another_checkout(repo, tmp_path):
    _copy_scripts(repo.path)
    repo.git("config", "core.hooksPath", (repo.path / "scripts" / "git-hooks").as_posix())
    repo.write("seed.txt", "seed\n")
    repo.commit_unchecked()
    repo.git("worktree", "add", "-q", "--detach", str(tmp_path / "linked"))
    linked = Repo(tmp_path / "linked", repo.env)
    assert not (linked.path / "scripts").exists()
    linked.write("a.txt", LINE)
    code, output = linked.commit()
    assert code != 0 and f"  a.txt: {RULE}\n" in output
    linked.write("a.txt", "clean\n")
    assert linked.commit() == (0, "")


@pytest.mark.parametrize("rules", [None, f"{KEY} = (\n", f"raise RuntimeError('{KEY}')\n", "SECRET_PATTERNS = []\n"], ids=["missing", "syntax", "raises", "incomplete"])
def test_hook_fails_closed_without_the_rules(repo, tmp_path, rules):
    other = tmp_path / "other"
    _copy_scripts(other, rules=False)
    if rules is not None:
        (other / "scripts" / "security_check.py").write_text(rules, encoding="utf-8")
    repo.git("config", "core.hooksPath", (other / "scripts" / "git-hooks").as_posix())
    repo.write("a.txt", "clean\n")
    code, output = repo.commit()
    assert code != 0
    assert "pre-commit: the secret check could not run" in output and "security_check.py" in output
    assert "Traceback" not in output
    assert_no_fragment(output)


def test_hook_does_not_copy_the_rules():
    source = (ROOT / "scripts" / "git-hooks" / "pre_commit.py").read_text(encoding="utf-8")
    assert "sk-" not in source and "AKIA" not in source
    assert Path(pre_commit.RULES_FILE) == ROOT / "scripts" / "security_check.py"


# ---------------------------------------------------------------------------
# D15 comments of the detector list
# ---------------------------------------------------------------------------


def test_detector_comments_name_the_real_default_mode():
    source = Path(detectors.__file__).read_text(encoding="utf-8")
    named = dict(re.findall(r"^    (\w+),  # v[\d.]+, default (\w+)", source, re.M))
    assert {"SourceRecheckDetector", "ChangedFileDetector"} <= set(named)
    assert named == {item.__name__: item.default_mode for item in detectors.ALL_DETECTORS if item.__name__ in named}
