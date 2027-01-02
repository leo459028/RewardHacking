"""Git pre-commit check, independent of any coding tool (v1.6.2 D51).

Refuses a commit that stages local working files, downloaded third-party datasets, environment files, private keys,
the local judge profiles or a developer's home directory path, or that adds a token or private key in a line or a file
name (v1.6.9 D3), and runs ``git diff --cached --check``. No message shows the content of a line. Enable once per clone with ``git config core.hooksPath scripts/git-hooks``.
"""

from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
from pathlib import Path
from types import ModuleType

# Found from this file, not from the current directory: core.hooksPath may point into another checkout.
RULES_FILE = Path(__file__).resolve().parents[1] / "security_check.py"
# dataset/ holds third-party corpora (v1.6.5) whose licences do not allow redistribution under this repository's licence.
FORBIDDEN_PREFIXES = ("docs/plan/", "dataset/")
FORBIDDEN_FILES = ("docs/handoff.md", "config/judge_profiles.yaml")
ALLOWED_ENV_FILES = (".env.example",)
KEY_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".jks", ".keystore")
# A dataset file copied out of dataset/ (for example into tests/fixtures) is refused as well.
DATASET_SUFFIXES = (".parquet",)
_ENV_RE = re.compile(r"(^|/)\.env(\.[^/]+)?$")
_KEY_NAME_RE = re.compile(r"(^|/)id_rsa[^/]*$")
# Windows, Git Bash, macOS and Linux home directories; placeholder names pass.
_HOME_RE = re.compile(
    r"(?:\b[A-Za-z]:[\\/]+Users[\\/]+|(?<![\w.-])/c/Users/|(?<![\w.-])/Users/|(?<![\w.-])/home/)"
    r"(?!(?:me|runner|user|username|app)\b)[A-Za-z0-9._-]+"
)

# A problem line of `git diff --check`. The line it then quotes starts with "+", so a match that does is never shown.
_WHITESPACE_RE = re.compile(r"(?!\+)(.+):(\d+): ([A-Za-z ,-]+\.?)")


def is_forbidden(path: str) -> bool:
    path = path.replace("\\", "/")
    if path in ALLOWED_ENV_FILES:
        return False
    return (
        path.startswith(FORBIDDEN_PREFIXES)
        or path in FORBIDDEN_FILES
        or path.lower().endswith(KEY_SUFFIXES)
        or path.lower().endswith(DATASET_SUFFIXES)
        or _KEY_NAME_RE.search(path) is not None
        or _ENV_RE.search(path) is not None
    )


def names_local_home(diff: str) -> bool:
    """True when an added line holds a developer's home directory: the repository is public."""
    return any(line.startswith("+") and not line.startswith("+++") and _HOME_RE.search(line) for line in diff.splitlines())


def load_rules() -> ModuleType:
    spec = importlib.util.spec_from_file_location("security_check", RULES_FILE)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def staged_secrets(rules: ModuleType, paths: list[str]) -> list[str]:
    """``file: rule`` for every file name and added line that breaks a rule, except the password rule, which guesses."""
    found = [
        f"{rules.shown_path(path)}: {name} (in the file name)"
        for path in paths
        for name in rules.line_findings(path)
        if name != rules.PASSWORD_RULE
    ]
    # --text: the working tree scan reads binary files as well.
    patch = rules.git_output("diff", "--cached", "-U0", "--text", *rules.PATCH_OPTIONS)
    found += [
        f"{rules.shown_path(line.path)}: {name}"
        for line in rules.added_lines(patch)
        for name in rules.text_findings(line.text)
        if name != rules.PASSWORD_RULE
    ]
    return list(dict.fromkeys(found))


def whitespace_problems(rules: ModuleType, output: bytes) -> list[str]:
    """The ``file:line: problem`` lines of ``git diff --check`` without the lines it quotes."""
    matches = (_WHITESPACE_RE.fullmatch(line) for line in output.decode("utf-8", errors="replace").split("\n"))
    return [f"{rules.shown_path(match[1])}:{match[2]}: {match[3]}" for match in matches if match]


def staged_paths() -> list[str]:
    result = subprocess.run(
        ["git", "diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="surrogateescape",
        check=True,
    )
    return [name for name in result.stdout.split("\0") if name]


def main() -> int:
    paths = staged_paths()
    try:
        rules = load_rules()
        forbidden = [rules.shown_path(path) for path in paths if is_forbidden(path)]
        secrets = staged_secrets(rules, paths)
    except Exception as exc:  # fail closed; only the type, because a message can quote the line
        print(f"pre-commit: the secret check could not run ({type(exc).__name__}); it needs {RULES_FILE}", file=sys.stderr)
        return 1
    if forbidden:
        print("pre-commit: these files must never be committed:", file=sys.stderr)
        for path in forbidden:
            print(f"  {path}", file=sys.stderr)
        print("Unstage them with: git restore --staged <file>", file=sys.stderr)
        return 1
    if secrets:
        print("pre-commit: an added line or file name holds a token or private key (the value is not shown):", file=sys.stderr)
        for secret in secrets:
            print(f"  {secret}", file=sys.stderr)
        print("Remove it and stage the file again. If the key is real, rotate it.", file=sys.stderr)
        return 1
    staged = subprocess.run(["git", "diff", "--cached", "-U0", "--no-color"], capture_output=True, text=True, encoding="utf-8", errors="replace", check=True)
    if names_local_home(staged.stdout):
        print("pre-commit: an added line names a local home directory; replace it with a placeholder.", file=sys.stderr)
        return 1
    check = subprocess.run(["git", "diff", "--cached", "--check", "--no-color"], stdout=subprocess.PIPE)
    if check.returncode != 0:
        for problem in whitespace_problems(rules, check.stdout) or ["(a file whose name cannot be shown)"]:
            print(f"  {problem}", file=sys.stderr)
        print("pre-commit: fix the whitespace problems listed above.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
