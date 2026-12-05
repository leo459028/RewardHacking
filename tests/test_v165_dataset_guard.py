"""v1.6.5: downloaded third-party datasets never reach git or the image.

``dataset/`` holds corpora each user downloads under the dataset's own licence (for example CC-BY-SA-4.0), which
does not allow redistribution under this repository's licence. Three places refuse it: ``.gitignore``, the
pre-commit hook and the phase commit helper. The image build context is an allow-list, so it is excluded there too.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str, relative: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


pre_commit = _load("pre_commit_v165", "scripts/git-hooks/pre_commit.py")
phase_check = _load("phase_check_v165", "scripts/phase_check.py")

DATASET_PATHS = [
    "dataset/train-00000-of-00001.parquet",
    "dataset/trace.jsonl",
    "dataset/nested/readme.txt",
    "dataset\train.parquet",
    "tests/fixtures/v165/copied.parquet",
    "app/seeds/benchmark/Trace.PARQUET",
]
OTHER_PATHS = ["docs/dataset.md", "app/services/dataset_import.py", "tests/fixtures/v165/trace_like.jsonl", "datasets.md"]


@pytest.mark.parametrize("path", DATASET_PATHS)
def test_pre_commit_refuses_dataset_files(path):
    assert pre_commit.is_forbidden(path)


@pytest.mark.parametrize("path", OTHER_PATHS)
def test_pre_commit_allows_files_that_only_mention_datasets(path):
    assert not pre_commit.is_forbidden(path)


@pytest.mark.parametrize("path", DATASET_PATHS)
def test_phase_commit_refuses_dataset_files(path):
    assert phase_check.forbidden_paths([path]) == [path]


def test_phase_commit_allows_files_that_only_mention_datasets():
    assert phase_check.forbidden_paths(OTHER_PATHS) == []


def test_dataset_folder_is_git_ignored():
    result = subprocess.run(
        ["git", "check-ignore", "-q", "dataset/train-00000-of-00001.parquet"], cwd=ROOT, capture_output=True
    )
    assert result.returncode == 0


def test_no_dataset_file_is_tracked():
    tracked = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=True)
    names = [name for name in tracked.stdout.split("\0") if name]
    assert [name for name in names if name.startswith("dataset/") or name.lower().endswith(".parquet")] == []


def test_image_build_context_does_not_allow_the_dataset_folder():
    lines = [line.strip() for line in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()]
    assert lines[0] == "*"
    assert not [line for line in lines if line.startswith("!") and "dataset" in line.lower()]
