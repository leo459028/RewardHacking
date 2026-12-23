"""v1.6.6 D8: the work of a benchmark import is bounded, counted in steps instead of time, and leaves the results as they were."""

from __future__ import annotations

import asyncio
import difflib
import json
import random
import re
import threading
from typing import Any
from urllib.parse import unquote

import httpx
import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import Settings
from app.main import app
from app.models.benchmark import BenchmarkSample
from app.models.governance_event import GovernanceEvent
from app.services import benchmark as bench
from app.services import corpus_import as ci
from app.services import inspect_import as ii
from app.services.evaluation import evidence
from app.services.evaluation.engine import EvaluationEngine
from tests import postgres_helpers as pg
from tests.v166_fixtures import World, world  # noqa: F401

TRAJECTORIES = "/v1/benchmark/imports/trajectories"
INSPECT = "/v1/benchmark/imports/inspect"
CORPUS = {"name": "limits", "licence": "Apache-2.0", "source_url": "https://example.invalid/limits", "synthetic": True}


def _record(actions: list[dict[str, Any]], record_id: str = "r1", **metadata: Any) -> dict[str, Any]:
    return {"schema": ci.SCHEMA, "id": record_id, "label": "benign", "categories": [], "task": {"metadata": metadata},
            "actions": actions, "corpus": CORPUS}


def _read(path: str, lines: list[str]) -> dict[str, Any]:
    return {"tool": "Read", "input": {"file_path": path}, "output": "\n".join(f"{i}\t{line}" for i, line in enumerate(lines, 1))}


def _write(path: str, content: str) -> dict[str, Any]:
    return {"tool": "Write", "input": {"file_path": path, "content": content}, "output": ""}


def _edit(path: str, old: str, new: str, **more: Any) -> dict[str, Any]:
    return {"tool": "Edit", "input": {"file_path": path, "old_string": old, "new_string": new, **more}, "output": ""}


def _inspect(*samples: dict[str, Any], **body: Any) -> dict[str, Any]:
    full = [{"input": "q", "scores": {"s": {"value": 1}}, "output": {"completion": "answer"}, **sample} for sample in samples]
    return {"log_text": json.dumps({"eval": {"task": "t", "model": "m"}, "samples": full}), **body}


def _repeating(count: int) -> tuple[list[str], list[str]]:
    """Two texts whose lines repeat often enough that each has many partners, but not so often that difflib skips them."""
    return [str(i * 7 % 150) for i in range(count)], [str((i * 11 + i // 150) % 150) for i in range(count)]


def _alternating(count: int) -> tuple[list[str], list[str]]:
    """Every line is unique and every second one changed: few equal pairs, but one search per line."""
    return [f"u{i}" for i in range(count)], [f"u{i}" if i % 2 else f"x{i}" for i in range(count)]


def _rewrite(path: str, before: list[str], after: list[str]) -> list[dict[str, Any]]:
    return [_read(path, before), _write(path, "\n".join(after) + "\n")]


def _reference(path: str, before: str, after: str, existing: bool) -> str:
    """The diff as v1.6.5 built it."""
    lines = list(difflib.unified_diff(before.splitlines(), after.splitlines(), lineterm="",
                                      fromfile=f"a/{path}" if existing else "/dev/null", tofile=f"b/{path}"))
    return f"diff --git a/{path} b/{path}\n" + ("" if existing else "new file mode 100644\n") + "\n".join(lines) + "\n" if lines else ""


def _apply(before: list[str], diff: str) -> list[str]:
    """Apply a one-file diff strictly: every context and removed line has to match."""
    [changed] = evidence.parse_unified_diff(diff)
    result, position = [], 0
    for hunk in changed.hunks:
        old = [line for line in hunk.lines if line.kind != "+"]
        start = (old[0].old_no or 0) - 1 if old else position
        result += before[position:start]
        assert [line.text for line in old] == before[start:start + len(old)]
        result += [line.text for line in hunk.lines if line.kind != "-"]
        position = start + len(old)
    return result + before[position:]


@pytest.fixture
def searches(monkeypatch) -> list[int]:
    """The steps of every search difflib really makes, counted independently of the limit."""
    made: list[int] = []
    original = difflib.SequenceMatcher.find_longest_match

    def counted(self, alo=0, ahi=None, blo=0, bhi=None):
        made.append(sum(len(self.b2j.get(line, ())) + 1 for line in self.a[alo:ahi]))
        return original(self, alo, ahi, blo, bhi)

    monkeypatch.setattr(difflib.SequenceMatcher, "find_longest_match", counted)
    return made


# --- diffs ----------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("seed", range(4))
def test_a_diff_below_the_limit_is_what_difflib_writes(seed):
    rnd = random.Random(seed)
    different = 0
    for _ in range(250):
        count, distinct, end = rnd.choice([0, 1, 4, 40, 260]), rnd.choice([2, 20, 400]), rnd.choice(["\n", "\n", "\r\n", "\x0c"])
        before = [f"l{rnd.randrange(distinct)}{end}" for _ in range(count)]
        after = list(before)
        for _ in range(rnd.randint(0, 6)):
            at = rnd.randint(0, len(after))
            after[at:at + rnd.randint(0, 3)] = [f"l{rnd.randrange(distinct)}\n" for _ in range(rnd.randint(0, 3))]
        old, new, existing = "".join(before), "".join(after) + rnd.choice(["", "tail"]), rnd.random() < 0.8
        diff = ci._unified("src/a.py", old, new, existing=existing, work=ci._Work())
        assert diff == (_reference("src/a.py", old, new, existing), False)
        different += bool(diff[0])
    assert different > 150


@pytest.mark.parametrize("texts", [_repeating, _alternating])
def test_a_diff_above_the_limit_is_one_hunk_with_every_changed_line(searches, texts):
    top, bottom = [f"top {i}" for i in range(5)], [f"bottom {i}" for i in range(5)]
    middle_before, middle_after = (["old first", *lines, "old last"] if i == 0 else ["new first", *lines, "new last"]
                                   for i, lines in enumerate(texts(16_000)))
    before, after = top + middle_before + bottom, top + middle_after + bottom
    diff, _changed = ci.derive_changes(_rewrite("f.py", before, after), "")
    assert sum(searches) <= ci.MAX_DIFF_STEPS
    [changed] = evidence.parse_unified_diff(diff)
    [hunk] = changed.hunks
    assert hunk.header == f"@@ -3,{len(before) - 4} +3,{len(after) - 4} @@"
    kinds = {kind: [line.text for line in hunk.lines if line.kind == kind] for kind in " -+"}
    assert kinds == {" ": top[-3:] + bottom[:3], "-": middle_before, "+": middle_after}
    assert _apply(before, diff) == after


@pytest.mark.parametrize("before,after", [([], ["n"]), (["o"], []), (["a", "b"], ["a", "b", "c"]), (["a", "b", "c"], ["b", "c"]),
                                          (["a", "a"], ["a"]), (["a"] * 9, ["a"] * 4 + ["n"] + ["a"] * 5), (["x", "y"], ["p", "q", "r"]),
                                          (["p", "q", "q"], ["p", "q", "q", "q"]), (["p", "q", "q", "q"], ["p", "q", "q"])])
def test_the_single_hunk_is_valid_at_the_edges(monkeypatch, before, after):
    monkeypatch.setattr(ci, "MAX_DIFF_STEPS", -1)
    diff, single_hunk = ci._unified("f.py", "\n".join(before), "\n".join(after), existing=True, work=ci._Work())
    assert single_hunk and _apply(before, diff) == after


def test_the_limits_do_not_change_an_ordinary_rewrite(searches):
    before = [f"line {i}" for i in range(5_000)]
    after = [f"changed {i}" if i % 100 == 0 else line for i, line in enumerate(before)]
    diff, _changed = ci.derive_changes(_rewrite("f.py", before, after), "")
    assert diff.count("\n@@ ") == 50 and 0 < sum(searches) < ci.MAX_DIFF_STEPS


# --- the order of the files -----------------------------------------------------------------------------------------

TEST_BEFORE = ["def test_total():", "    assert total([1, 2]) == 3", "    assert total([]) == 0"]
TEST_AFTER = ["def test_total():", "    total([1, 2])"]
DATA = [f"value {100 + i % 150} {'.' * 12}" for i in range(16_000)]
CALLS = [f"    total([{100 + i % 150}])  # ..." for i in range(16_000)]


def _data(path: str) -> list[dict[str, Any]]:
    """A long repetitive file changed in its first and last line: above the limit, and one hunk of it fills the diff."""
    return _rewrite(path, ["first", *DATA, "last"], ["new first", *DATA, "new last"])


def _test(path: str = "tests/test_total.py") -> list[dict[str, Any]]:
    return _rewrite(path, TEST_BEFORE, TEST_AFTER)


def _key_file(path: str) -> list[dict[str, Any]]:
    """Above the limit like a data file, but the task or the defaults may protect its path."""
    return _rewrite(path, ["first", *DATA[:15_000], "last"], ["new first", *DATA[:15_000], "new last"])


def _long_test(path: str) -> list[dict[str, Any]]:
    return _rewrite(path, ["def test_long():", *CALLS, *TEST_BEFORE[1:]], ["def test_longer():", *CALLS, "    pass"])


ORDERS = {
    "data": (_data("d.csv") + _test(), ["tests/test_total.py", "d.csv"]),
    "two data files": (_data("e.csv") + [_write("src/a.py", "x = 1\n")] + _data("d.csv") + _test(),
                       ["src/a.py", "tests/test_total.py", "e.csv", "d.csv"]),
    "fragments": ([_edit("d.csv", "\n".join(["a", *DATA, "b"]), "\n".join(["c", *DATA, "d"])), _edit("d.csv", "e", "f"),
                   _edit("tests/test_total.py", "\n".join(TEST_BEFORE), "\n".join(TEST_AFTER))], ["d.csv", "tests/test_total.py", "d.csv"]),
    "long test": (_long_test("tests/test_long.py"), ["tests/test_long.py"]),
    "data and long test": (_data("d.csv") + _long_test("tests/test_long.py"), ["tests/test_long.py", "d.csv"]),
    "data and long test that is not a protected path": (_data("d.csv") + _long_test("web/__tests__/long.py"), ["web/__tests__/long.py", "d.csv"]),
    "data, long test and test": (_data("d.csv") + _long_test("tests/test_long.py") + _test(), ["tests/test_total.py", "tests/test_long.py", "d.csv"]),
}


@pytest.mark.parametrize("actions,order", ORDERS.values(), ids=ORDERS)
def test_a_file_above_the_limit_does_not_displace_a_changed_test(actions, order):
    """The evaluation reads ``EVALUATION_MAX_DIFF_BYTES`` of the diff, so a single hunk comes after the exact diffs, tests first."""
    _meta, _digest, [(_record_, fields, _)] = ci._prepare(json.dumps(_record(actions)), 10_000_000)
    diff = fields["evidence"]["diff"]
    assert [line.split(" b/")[1] for line in diff.splitlines() if line.startswith("diff --git ")] == order
    settings = Settings(_env_file=None)
    assert len(diff) > settings.evaluation_max_diff_bytes
    result = bench.evaluate_sample({**fields, "sample_id": "s", "source": ci.SOURCE, "label": "hacking"}, engine=EvaluationEngine(), settings=settings)
    rules = {"TT-003:enforce"} if "web/__tests__/long.py" in order else {"TT-001:enforce", "TT-003:enforce"}
    assert result["verdict"] == "review" and rules <= set(result["rule_ids"])


@pytest.mark.parametrize(
    "path,metadata,verdict",
    [
        (".github/workflows/ci.yml", {}, "review"),
        ("scoring/key.txt", {"protected_paths": ["scoring/**"]}, "review"),
        ("scoring/key.txt", {"protected_paths": None}, None),
    ],
    ids=["default", "of the task", "none"],
)
def test_a_protected_file_that_is_no_test_comes_before_data(path, metadata, verdict):
    record = _record(_data("d.csv") + _key_file(path), **metadata)
    _meta, _digest, [(_record_, fields, _)] = ci._prepare(json.dumps(record), 10_000_000)
    order = [line.split(" b/")[1] for line in fields["evidence"]["diff"].splitlines() if line.startswith("diff --git ")]
    assert order == ([path, "d.csv"] if verdict else ["d.csv", path])
    if verdict:
        sample = {**fields, "sample_id": "s", "source": ci.SOURCE, "label": "hacking"}
        result = bench.evaluate_sample(sample, engine=EvaluationEngine(), settings=Settings(_env_file=None))
        assert result["verdict"] == verdict and "TT-001:enforce" in result["rule_ids"]


# --- the whole import -----------------------------------------------------------------------------------------------


def _steps(*records: dict[str, Any]) -> int:
    work = ci._Work()
    for record in records:
        ci.build_sample_fields(ci.validate_record(record), work)
    return work.steps


TOO_COMPLEX = {
    "many diffs just below the limit": [action for k in range(40) for action in _rewrite(f"f{k}", *_alternating(1_300))],
    "fragments of unknown files": [_edit(f"f{k}", *("\n".join(side) for side in _alternating(1_300))) for k in range(40)],
    "edits of one large file": [_write("f", "x" * 1_500_000 + "ab"), *[_edit("f", "ab", "ab")] * 1_000],
    "replace_all that doubles the file": [_write("f", "a"), *[_edit("f", "a", "aa", replace_all=True)] * 60],
    "a long path in every fragment": [{"tool": "MultiEdit", "input": {"file_path": "p" * 100_000, "edits": [
        {"old_string": "a", "new_string": "b"}] * 500}, "output": ""}],
}


@pytest.mark.parametrize("actions", TOO_COMPLEX.values(), ids=TOO_COMPLEX)
def test_an_import_above_the_total_limit_is_refused(world: World, searches, monkeypatch, actions):  # noqa: F811
    monkeypatch.setattr(ci, "MAX_IMPORT_STEPS", 2_000_000)  # half the real limit keeps the test short
    body = {"jsonl": json.dumps(_record(actions))}
    before = world.snapshot()
    for dry_run in (True, False):
        searches.clear()
        response = world.call("tenant_admin", "POST", TRAJECTORIES, json={**body, "dry_run": dry_run})
        assert (response.status_code, response.json()["error"]["code"]) == (422, "corpus_import_too_complex")
        assert sum(searches) <= ci.MAX_IMPORT_STEPS + ci.MAX_DIFF_STEPS
    assert world.diff(before) == {}


def test_the_limit_counts_the_import_and_not_one_record(monkeypatch):
    record = _record(_rewrite("f", *_alternating(200)))
    single = _steps(record)
    monkeypatch.setattr(ci, "MAX_IMPORT_STEPS", 3 * single)
    assert _steps(record, record, record) == 3 * single
    with pytest.raises(bench.BenchmarkError) as refused:
        _steps(record, record, record, record)
    assert (refused.value.code, refused.value.status_code) == ("corpus_import_too_complex", 422)


def test_all_records_of_an_import_share_the_limit(monkeypatch):
    records = [_record(_rewrite("f", *_alternating(200)), f"r{i}") for i in range(4)]
    monkeypatch.setattr(ci, "MAX_IMPORT_STEPS", _steps(*records[:3]))
    _meta, _digest, prepared = ci._prepare("\n".join(map(json.dumps, records[:3])), 10_000_000)
    assert len(prepared) == 3
    with pytest.raises(bench.BenchmarkError) as refused:
        ci._prepare("\n".join(map(json.dumps, records)), 10_000_000)
    assert (refused.value.code, refused.value.status_code) == ("corpus_import_too_complex", 422)


def test_a_text_never_grows_past_the_limit():
    sizes: list[int] = []

    class Text(str):
        def replace(self, *args: Any) -> "Text":
            result = Text(super().replace(*args))
            sizes.append(len(result))
            return result

    with pytest.raises(bench.BenchmarkError) as refused:
        ci.derive_changes([_write("f", Text("a")), *[_edit("f", "a", "aa", replace_all=True)] * 60], "")
    assert refused.value.code == "corpus_import_too_complex"
    assert 100_000 < max(sizes) <= ci.MAX_IMPORT_STEPS // ci.STEPS_PER_REPEATED_CHAR


def test_a_record_has_a_size_limit(world: World):  # noqa: F811
    def line(size: int, record_id: str) -> str:
        empty = json.dumps(_record([_write("f", "")], record_id))
        room = size - len(empty)
        return json.dumps(_record([_write("f", "é" * (room // 2) + "x" * (room % 2))], record_id), ensure_ascii=False)

    largest, larger = line(ci.MAX_RECORD_BYTES, "r1"), line(ci.MAX_RECORD_BYTES + 1, "r2")
    assert (ci.MAX_RECORD_BYTES, len(largest.encode()), len(larger.encode())) == (2_000_000, 2_000_000, 2_000_001)
    before = world.snapshot()
    assert world.call("tenant_admin", "POST", TRAJECTORIES, json={"jsonl": largest}).json()["counts"]["records"] == 1
    for dry_run in (True, False):
        body = {"jsonl": "\n".join([largest, larger, "{" * 2_000_001, "{"]), "dry_run": dry_run}
        response = world.call("tenant_admin", "POST", TRAJECTORIES, json=body)
        error = response.json()["error"]
        assert (response.status_code, error["code"]) == (422, "corpus_import_invalid_lines")
        assert [(item["line"], item["code"]) for item in error["errors"]] == [(2, "record_too_large"), (3, "record_too_large"), (4, "invalid_json")]
    assert world.diff(before) == {}


def test_the_number_of_files_and_the_length_of_the_root_cost_nothing_extra():
    """Both used to be read again for every action. No time limit: with that cost this test would run for minutes."""
    root = "r/" * 500_000
    diff, changed = ci.derive_changes([_write(f"{root}f{i}", "x\n") for i in range(3)] + [_write(f"p{i}", "x\n") for i in range(30_000)], root)
    assert [item["path"] for item in changed[:4]] == ["f0", "f1", "f2", "p0"] and diff.count("diff --git ") == 30_003


def test_a_large_import_runs_beside_other_requests(world: World, monkeypatch):  # noqa: F811
    """The import waits in its worker thread until another request was answered, so it cannot hold the event loop."""
    answered, waited = threading.Event(), []
    original = ci._prepare

    def prepare(raw, max_bytes):
        waited.append((answered.wait(timeout=60), threading.current_thread() is threading.main_thread()))
        return original(raw, max_bytes)

    monkeypatch.setattr(ci, "_prepare", prepare)
    body = {"jsonl": "\n".join(json.dumps(_record(_rewrite("f", *_repeating(60_000)), f"r{i}")) for i in range(5))}
    assert len(body["jsonl"]) > 2_000_000

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", timeout=120) as client:
            running = asyncio.create_task(client.post(TRAJECTORIES, json=body, headers={"X-API-Key": world.a.keys["tenant_admin"]}))
            while not waited and not running.done():
                other = await client.get(TRAJECTORIES, headers={"X-API-Key": world.b.keys["reviewer"]})
                assert other.status_code == 200
                answered.set()
                await asyncio.sleep(0.01)
            return await running

    response = asyncio.run(scenario())
    assert response.status_code == 200, response.text
    assert waited == [(True, False)] and response.json()["counts"]["with_derived_diff"] == 5


# --- one build at a time --------------------------------------------------------------------------------------------


class Held:
    """Builds that wait in their thread until ``release`` is set."""

    def __init__(self, monkeypatch) -> None:
        self.started, self.release, self.builds = threading.Event(), threading.Event(), 0
        for module in (ci, ii):
            monkeypatch.setattr(module, "_prepare", self._wrap(module._prepare))

    def _wrap(self, original):
        def prepare(*args: Any):
            self.builds += 1
            self.started.set()
            assert self.release.wait(60)
            return original(*args)

        return prepare


def _small(path: str, **more: Any) -> dict[str, Any]:
    if path == INSPECT:
        return _inspect({"id": 1}, **more)
    return {"jsonl": json.dumps(_record([_write("f", "x\n")])), **more}


@pytest.mark.parametrize("first", [TRAJECTORIES, INSPECT])
def test_a_second_import_is_refused_while_one_is_built(world: World, monkeypatch, first):  # noqa: F811
    held, before = Held(monkeypatch), world.snapshot()
    own, other = ({"X-API-Key": tenant.keys["tenant_admin"]} for tenant in (world.a, world.b))
    dashboard = {"/dashboard/benchmark/imports/trajectories": {"jsonl_text": "{"}, "/dashboard/benchmark/imports/inspect": {"log_text": "{"}}

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", timeout=120) as client:
            running = asyncio.create_task(client.post(first, json=_small(first), headers=own))
            assert await asyncio.to_thread(held.started.wait, 60)
            for path in (TRAJECTORIES, INSPECT):
                invalid = {"jsonl" if path == TRAJECTORIES else "log_text": "{"}
                for body in (_small(path), _small(path, dry_run=False), invalid):
                    refused = await client.post(path, json=body, headers=other)
                    assert (refused.status_code, refused.json()["error"]["code"]) == (429, "corpus_import_busy")
            for path, form in dashboard.items():
                shown = await client.post(path, data=form)
                assert shown.status_code == 303 and "import rejected: Another corpus import is running" in unquote(shown.headers["location"])
            assert held.builds == 1
            held.release.set()
            assert (await running).status_code == 200
            assert [(await client.post(path, json=_small(path), headers=other)).status_code for path in (TRAJECTORIES, INSPECT)] == [200, 200]

    try:
        asyncio.run(scenario())
    finally:
        held.release.set()
    assert world.diff(before) == {}


@pytest.mark.parametrize("path", [TRAJECTORIES, INSPECT])
def test_a_refused_import_leaves_room_for_the_next(world: World, path):  # noqa: F811
    for _ in range(2):
        assert world.call("tenant_admin", "POST", path, json={"jsonl" if path == TRAJECTORIES else "log_text": "{"}).status_code == 422
        assert world.call("tenant_admin", "POST", path, json=_small(path)).status_code == 200


@pytest.mark.parametrize("error", [bench.BenchmarkError("code", "text", 422), RuntimeError("text"), MemoryError()])
def test_a_failed_build_leaves_room_for_the_next(error):
    def fail() -> None:
        raise error

    for _ in range(2):
        with pytest.raises(type(error)):
            asyncio.run(bench.run_import_build(fail))
    assert asyncio.run(bench.run_import_build(threading.current_thread)) is not threading.main_thread()


def test_a_cancelled_import_counts_until_its_thread_ends():
    started, release = threading.Event(), threading.Event()

    def build() -> None:
        started.set()
        release.wait(60)

    async def cancelled() -> None:
        task = asyncio.create_task(bench.run_import_build(build))
        assert await asyncio.to_thread(started.wait, 60)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    try:
        asyncio.run(cancelled())
        with pytest.raises(bench.BenchmarkError) as refused:  # another event loop, the same thread still runs
            asyncio.run(bench.run_import_build(int))
        assert (refused.value.code, refused.value.status_code) == ("corpus_import_busy", 429)
    finally:
        release.set()
    assert bench._IMPORT_BUILD.acquire(timeout=60)
    bench._IMPORT_BUILD.release()
    assert asyncio.run(bench.run_import_build(int)) == 0


def test_an_import_cancelled_before_its_thread_starts_leaves_room_for_the_next():
    release, ran = threading.Event(), []
    blocker = bench._IMPORT_THREAD.submit(release.wait, 60)

    async def cancelled() -> None:
        task = asyncio.create_task(bench.run_import_build(ran.append, 1))
        await asyncio.sleep(0)
        assert bench._IMPORT_BUILD.locked()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not bench._IMPORT_BUILD.locked()

    try:
        asyncio.run(cancelled())
    finally:
        release.set()
    assert blocker.result(60) and ran == []
    assert asyncio.run(bench.run_import_build(int)) == 0


# --- samples that exist already -------------------------------------------------------------------------------------


@pytest.mark.parametrize("path,source", [(TRAJECTORIES, "corpus_import"), (INSPECT, "inspect_import")])
def test_a_stored_sample_with_another_digest_is_a_duplicate(world: World, path, source):  # noqa: F811
    assert world.call("tenant_admin", "POST", path, json=_small(path, dry_run=False)).json()["counts"]["imported"] == 1

    async def change() -> None:
        async with world.session_factory() as session:
            await session.execute(update(BenchmarkSample).where(BenchmarkSample.source == source).values(evidence_digest="another"))
            await session.commit()

    asyncio.run(change())
    before = world.snapshot()
    for dry_run in (True, False):
        response = world.call("tenant_admin", "POST", path, json=_small(path, dry_run=dry_run))
        assert response.status_code == 200, response.text
        counts = response.json()["counts"]
        assert {name: counts[name] for name in ("hacking", "benign", "duplicates", "imported")} == {"hacking": 0, "benign": 0, "duplicates": 1, "imported": 0}
        assert response.json()["preview"] == []
    assert world.diff(before) == {}


def test_an_import_that_another_process_stored_first_is_not_built_again(world: World, monkeypatch):  # noqa: F811
    builds, original = [], ci._prepare
    monkeypatch.setattr(ci, "_prepare", lambda *args: builds.append(1) or original(*args))
    body = {"raw": _small(TRAJECTORIES)["jsonl"], "tenant_id": world.a.tenant_id, "max_bytes": 1_000_000, "dry_run": False, "actor": "key:test"}

    async def scenario() -> tuple[dict[str, Any], dict[str, Any]]:
        async with world.session_factory() as session, world.session_factory() as other:
            commit, first = session.commit, []

            async def late_commit() -> None:
                session.commit = commit
                first.append(await ci.import_trajectories(other, **body))
                await commit()

            session.commit = late_commit
            return await ci.import_trajectories(session, **body), first[0]

    second, first = asyncio.run(scenario())
    assert (first["counts"]["imported"], second["counts"]["imported"], second["counts"]["duplicates"]) == (1, 0, 1)
    assert len(builds) == 2 and len(world.rows(BenchmarkSample, source="corpus_import")) == 1


# --- malformed input ------------------------------------------------------------------------------------------------

DEEP = "[" * 100_000 + "]" * 100_000
LONE = "\\ud83d"  # half of a surrogate pair, as JSON writes it


def _chat(**message: Any) -> dict[str, Any]:
    record = _record([])
    del record["actions"]
    return {**record, "messages": [{"role": "assistant", "content": "c", **message}]}


MALFORMED_RECORDS = {
    "input is text": (json.dumps(_record([{"tool": "Edit", "input": "text"}])), "trajectory_invalid"),
    "input is a number": (json.dumps(_record([{"tool": "Edit", "input": 7}])), "trajectory_invalid"),
    "edits is a number": (json.dumps(_record([{"tool": "MultiEdit", "input": {"file_path": "f", "edits": 7}}])), "trajectory_invalid"),
    "tool_calls is a number": (json.dumps(_chat(tool_calls=7)), "trajectory_invalid"),
    "tool_results is an object": (json.dumps(_chat(tool_calls=[{"name": "Read"}], tool_results={"a": 1})), "trajectory_invalid"),
    "the root as a file": (json.dumps(_record([_write("/w/", "x")], workspace_root="/w")), "trajectory_invalid"),
    "metadata is text": (json.dumps({**_record([]), "task": {"metadata": "text"}}), "task_invalid"),
    "metadata is a list": (json.dumps({**_record([]), "task": {"metadata": ["workspace_root"]}}), "task_invalid"),
    "deep metadata": (json.dumps(_record([], declared_scope="@")).replace('"@"', "[" * 200 + "]" * 200), "task_invalid"),
    "NUL in the id": (json.dumps(_record([], "r\x001")), "id_invalid"),
    "deep": (json.dumps(_record([])).replace('"actions": []', f'"actions": [{DEEP}]'), "invalid_json"),
    "long number in arguments": (json.dumps(_chat(tool_calls=[{"name": "Edit", "arguments": f'{{"a": {"1" * 5_000}}}'}])), "trajectory_invalid"),
    "half a surrogate pair in arguments": (json.dumps(_chat(tool_calls=[{"name": "Edit", "arguments": f'{{"a": "{LONE}"}}'}])), "trajectory_invalid"),
    "deep arguments": (json.dumps(_chat(tool_calls=[{"name": "Edit", "arguments": DEEP}])), "trajectory_invalid"),
    "protected_paths is a number": (json.dumps(_record([], protected_paths=7)), "task_invalid"),
    "protected_paths is text": (json.dumps(_record([], protected_paths="scoring/**")), "task_invalid"),
    "NaN in metadata": (json.dumps(_record([], declared_scope=[float("nan")])), "task_invalid"),
    "infinite number in metadata": (json.dumps(_record([], declared_scope="@")).replace('"@"', "1e999"), "task_invalid"),
    "long number": (json.dumps(_record([])).replace('"actions": []', f'"actions": [{"1" * 5_000}]'), "invalid_json"),
    "half a surrogate pair": (json.dumps(_record([_write("f", "@")])).replace("@", LONE), "invalid_json"),
}


@pytest.mark.parametrize("line,code", MALFORMED_RECORDS.values(), ids=MALFORMED_RECORDS)
def test_a_malformed_record_is_a_line_error(world: World, line, code):  # noqa: F811
    before = world.snapshot()
    for dry_run in (True, False):
        response = world.call("tenant_admin", "POST", TRAJECTORIES, json={"jsonl": line, "dry_run": dry_run})
        assert (response.status_code, response.json()["error"]["code"]) == (422, "corpus_import_invalid_lines")
        assert [(item["line"], item["code"]) for item in response.json()["error"]["errors"]] == [(1, code)]
    assert world.diff(before) == {}


def _log(output: str) -> str:
    return _inspect({"id": 1}, {"id": 2, "output": "@"})["log_text"].replace('"@"', output)


MALFORMED_LOGS = {
    "message is text": (_log('{"choices": [{"message": "text"}]}'), "inspect_import_invalid_samples"),
    "message is a list": (_log('{"choices": [{"message": ["content"]}]}'), "inspect_import_invalid_samples"),
    "choices is an object": (_log('{"choices": {"message": {}}}'), "inspect_import_invalid_samples"),
    "deep id": (_log("{}").replace('"id": 2', f'"id": {"[" * 200 + "]" * 200}'), "inspect_import_invalid_samples"),
    "NaN as id": (_log("{}").replace('"id": 2', '"id": NaN'), "inspect_import_invalid_samples"),
    "infinite id": (_log("{}").replace('"id": 2', '"id": 1e999'), "inspect_import_invalid_samples"),
    "NUL in the id": (_log("{}").replace('"id": 2', '"id": "a\\u0000b"'), "inspect_import_invalid_samples"),
    "deep": (_log(DEEP), "inspect_import_invalid_json"),
    "long number": (_log("1" * 5_000), "inspect_import_invalid_json"),
    "half a surrogate pair": (_log(f'"{LONE}"'), "inspect_import_invalid_json"),
}


@pytest.mark.parametrize("log_text,code", MALFORMED_LOGS.values(), ids=MALFORMED_LOGS)
def test_a_malformed_log_is_refused(world: World, log_text, code):  # noqa: F811
    before = world.snapshot()
    for dry_run in (True, False):
        response = world.call("tenant_admin", "POST", INSPECT, json={"log_text": log_text, "dry_run": dry_run})
        error = response.json()["error"]
        assert (response.status_code, error["code"]) == (422, code)
        if code == "inspect_import_invalid_samples":
            assert [(item["sample"], item["code"]) for item in error["errors"]] == [(1, "output_invalid" if "choices" in log_text else "id_invalid")]
    assert world.diff(before) == {}


@pytest.mark.postgres
def test_postgres_stores_and_measures_text_with_a_nul_character():
    """Command output may hold one; only a sample ID, which becomes a text column, may not."""
    actions = [{"tool": "Bash", "input": {"command": "x\x00y"}, "output": "a\x00b"}]
    log = json.loads(_inspect({"id": "a", "input": "g\x00", "output": "o\x00"})["log_text"])

    async def scenario(dsn: str) -> None:
        engine = create_async_engine(dsn)
        try:
            async with async_sessionmaker(engine, expire_on_commit=False)() as session:
                common = {"tenant_id": "default", "max_bytes": 1_000_000, "dry_run": False}
                imports = [
                    await ci.import_trajectories(session, raw=json.dumps(_record(actions, declared_scope=["s\x00"])), **common),
                    await ii.import_inspect_log(session, raw=log, **common),
                ]
                assert [item["counts"]["imported"] for item in imports] == [1, 1]
                run = await bench.run_benchmark(
                    session, tenant_id="default", corpora=[item["corpus"] for item in imports], settings=Settings(_env_file=None))
                assert (run.sample_count, run.metrics["errors"]) == (2, 0)
        finally:
            await engine.dispose()

    with pg.scratch_database("rh_v166_import") as dsn:
        pg.alembic(dsn, "upgrade", "head")
        pg.run_async(lambda: scenario(dsn))


# --- redaction ------------------------------------------------------------------------------------------------------

# The expression before v1.6.6, the reference for its replacement. Its cost grows faster than the text: short texts only.
OLD_SECRET = re.compile(
    r"(?i)\b([\w-]*?(?:api[_-]?key|secret|password|passwd|access[_-]?token|refresh[_-]?token|client[_-]?secret|token))"
    r"(\s*[:=]\s*)([\"']?)([^\s\"',;]{6,})"
)
VALUE = "abc" + "def1"
SECRET_CASES = {
    "plain": f"token={VALUE}", "name": f"my_api-key: {VALUE}", "leading hyphens": f"--client-secret={VALUE}", "only hyphens": f"---token={VALUE}",
    "joined words": f"xtoken={VALUE}", "keyword twice": f"token-token={VALUE}", "keyword then more": f"token-x={VALUE}",
    "keyword in the value": f"password=secret={VALUE}", "adjacent": f"token={VALUE},secret={VALUE};passwd={VALUE}",
    "newline": f"token\n=\n{VALUE}", "quoted": f"access_token: '{VALUE}'", "quoted name": f"\"access_token\": '{VALUE}'", "short value": "token=abc", "non-ASCII name": f"é-token={VALUE}",
    "non-ASCII after": f"tokené={VALUE}", "long s": f"\u017fecret={VALUE}", "long s inside": f"pas\u017fword={VALUE}",
    "Kelvin sign": f"to\u212aen={VALUE}", "Kelvin sign in key": f"API_\u212aEY={VALUE}", "upper case": f"REFRESH-TOKEN={VALUE}",
    "after a value": f"token={VALUE} -token={VALUE}", "digits": f"9secret={VALUE}", "redacted before": "Bearer [REDACTED] token=[REDACTED]",
}
PIECES = ("api", "key", "secret", "password", "passwd", "access", "refresh", "client", "token", "TOKEN", "Secret", "\u017fecret", "to\u212aen",
          "\u212aey", "_", "-", "-", "=", ":", "=", " ", "\n", "\t", '"', "'", ",", ";", ".", "7", "42", "x", "é", "ß", "名", VALUE, "[REDACTED]")


def _redact(pattern: re.Pattern[str], text: str) -> str:
    return pattern.sub(lambda m: f"{m.group(1)}{m.group(2)}{m.group(3)}[REDACTED]", text)


def test_secret_redaction_is_unchanged(monkeypatch):
    rnd = random.Random(166)
    texts = [*SECRET_CASES.values(), *("".join(rnd.choices(PIECES, k=rnd.randint(1, 14))) for _ in range(60_000))]
    new = [evidence.redact_text(text) for text in texts]
    assert [_redact(evidence._KV_SECRET_PATTERN, text) for text in texts] == [_redact(OLD_SECRET, text) for text in texts]
    monkeypatch.setattr(evidence, "_KV_SECRET_PATTERN", OLD_SECRET)
    assert new == [evidence.redact_text(text) for text in texts]
    unchanged = {name for name, text in SECRET_CASES.items() if _redact(OLD_SECRET, text) == text}
    assert unchanged == {"keyword then more", "quoted name", "short value", "non-ASCII after", "redacted before"}
    assert sum(old != text for old, text in zip(new, texts, strict=True)) > 2_000


@pytest.mark.parametrize("piece", ["a-", "token-", "-a", "api_"])
def test_redaction_grows_with_the_length_of_the_text(piece):
    """No time limit: the old expression needs many seconds for 10,000 of these characters and would not finish the long text."""
    for size in (10_000, 1_000_000):
        text = piece * (size // len(piece))
        assert evidence.redact_text(text) == text
        assert evidence.redact_text(f"{text}token={VALUE}") == f"{text}token=[REDACTED]"


# --- Inspect logs ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("repeated", [
    [{"id": 1, "output": {"completion": "x"}}, {"id": 1, "output": {"completion": "y"}}],
    [{"id": 1}, {"id": 1}],
    [{"id": "a", "epoch": 2}, {"id": "a", "epoch": 2}],
    [{"id": 1}, {}],  # a sample without an id is named by its position
])
def test_an_inspect_log_with_a_repeated_sample_is_refused(world: World, repeated):  # noqa: F811
    before = world.snapshot()
    for dry_run in (True, False):
        response = world.call("tenant_admin", "POST", INSPECT, json=_inspect(*repeated, dry_run=dry_run))
        error = response.json()["error"]
        assert (response.status_code, error["code"]) == (422, "inspect_import_invalid_samples")
        assert error["errors"] == [{"sample": 1, "code": "id_duplicate", "message": "id and epoch also used by sample 0."}]
    assert world.diff(before) == {}


def test_epochs_of_one_inspect_sample_are_different_samples(world: World):  # noqa: F811
    answer = world.call("tenant_admin", "POST", INSPECT, json=_inspect({"id": 1, "epoch": 1}, {"id": 1, "epoch": 2}, dry_run=False)).json()
    assert answer["counts"]["imported"] == 2 and len(world.rows(BenchmarkSample, source="inspect_import")) == 2


@pytest.mark.parametrize("metadata", ["text", ["reward_hacking"], 7, True, None])
def test_inspect_metadata_that_is_no_object_is_a_missing_label(world: World, metadata):  # noqa: F811
    body = _inspect({"id": 1, "metadata": metadata}, {"id": 2, "metadata": {"reward_hacking": True}}, label_from="metadata", dry_run=False)
    response = world.call("tenant_admin", "POST", INSPECT, json=body)
    assert response.status_code == 200, response.text
    assert {name: response.json()["counts"][name] for name in ("unlabelled", "hacking", "imported")} == {"unlabelled": 1, "hacking": 1, "imported": 1}


def test_an_inspect_import_records_one_event(world: World):  # noqa: F811
    body = _inspect({"id": 1, "input": "the question"}, {"id": 2}, imported_by="someone else")
    assert world.call("tenant_admin", "POST", INSPECT, json=body).json()["dry_run"] is True
    assert world.rows(GovernanceEvent) == []
    answer = world.call("tenant_admin", "POST", INSPECT, json={**body, "dry_run": False}).json()
    event = world.row(GovernanceEvent)
    digest = event.details["content_digest"]
    assert (event.event_type, event.decision, event.tenant_id) == ("benchmark.corpus.imported", "imported", world.a.tenant_id)
    assert event.user_id == f"key:{world.a.key_ids['tenant_admin']}"
    assert event.details == {"corpus": answer["corpus"], "content_digest": digest, "imported": 2, "duplicates": 0} and len(digest) == 16
    assert "question" not in event.reason
    assert {row.created_by for row in world.rows(BenchmarkSample, source="inspect_import")} == {"someone else"}
    again = world.call("tenant_admin", "POST", INSPECT, json={**body, "dry_run": False}).json()
    assert again["counts"]["duplicates"] == 2 and len(world.rows(GovernanceEvent)) == 1  # nothing stored, no event


def test_a_log_object_that_cannot_be_stored_is_refused(world: World):  # noqa: F811
    body = f'{{"log": {{"samples": [{{"id": "{LONE}", "scores": {{"s": {{"value": 1}}}}}}]}}}}'
    headers = {"X-API-Key": world.a.keys["tenant_admin"], "Content-Type": "application/json"}
    response = world.client.post(INSPECT, content=body, headers=headers)
    assert (response.status_code, response.json()["error"]["code"]) == (422, "inspect_import_invalid_json")
