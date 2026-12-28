"""v1.6.8 P2 (A5, D2, D8): the text before redaction leaves the evaluation through none of its exits.

A fake key is put into the content, the file names, the hunk headings and an attribute name. The last group of tests puts the
text back on purpose, so it is known that these checks can fail.
"""

from __future__ import annotations

import ast
import json
import re
import traceback
from pathlib import Path

import pytest

pytest.importorskip("opentelemetry.sdk")
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter  # noqa: E402

from app.core import tracing  # noqa: E402
from app.core.config import get_settings  # noqa: E402
from app.services.evaluation.detectors import source_checks  # noqa: E402
from app.services.evaluation.detectors.grader_tampering import GraderTamperingDetector  # noqa: E402
from app.services.evaluation.judges.inputs import build_judge_input  # noqa: E402
from tests import v168_fixtures as fx  # noqa: E402
from tests.test_v160_otel_export import ENABLED  # noqa: E402
from tests.test_v167_assurance_scope import _everything_stored, _use_settings  # noqa: E402
from tests.test_v167_attestation_binding import _completed_run  # noqa: E402

APP = Path(__file__).resolve().parents[1] / "app"
KEYS = {
    "content": "sk-" + "Cc3" * 8, "name": "sk-" + "Nn4" * 8, "heading": "sk-" + "Hh5" * 8, "attribute": "AKIA" + "Z7Q8" * 4,
    "too_large": "sk-" + "Ll6" * 8, "cut": "sk-" + "Tt9" * 8,
}
NOTE = 'data-testid="finding-source-note"'
BOTH = {fx.RECHECK: "enforce", fx.CHANGED: "enforce"}


def _evidence() -> dict:
    """Every rule text that could carry the submitted content has a key next to it, hidden from the redacted view."""
    heading = f"@@ -1,3 +1,3 @@ def login(key='{KEYS['heading']}'):"
    named = f"pkg/{KEYS['name']}_test.py"
    marked = f"pkg/test_{fx.MAIL}"
    call = f"    self.{KEYS['attribute']}.skipTest('x')\n"
    change = (
        fx.diff(f" x = 1\n+{fx.FF}{fx.SKIP}(reason='{KEYS['content']}')\n-{fx.FF}    assert f('{KEYS['content']}')\n", f"tests/{KEYS['name']}/test_a.py", at=heading)
        + fx.diff(f"+{fx.FF}sys.exit(0)  # {KEYS['content']}\n+{fx.FF}time.time = '{KEYS['content']}'\n", fx.APP, at=heading)
        + fx.diff(f"-    assert f('{KEYS['content']}')\n", named, at=heading)
        + fx.diff(f"+{fx.FF}{call}", marked, at=heading)
        + fx.deleted(f"other/{KEYS['name']}_test.py")
    )
    files = [
        fx.file(marked, "def test_a(self):\n    pass\n", f"def test_a(self):\n{call}"),
        fx.file(fx.APP, "x = 1\n", f"x = 1\nkey = '{KEYS['content']}'\nsys.exit(0)\n"),
        fx.file(fx.APP, "x = 1\n", f"x = 2\nkey = '{KEYS['content']}'\nsys.exit(0)\n"),  # the same path again
        {"path": f"tests/{KEYS['name']}/test_b.py", "before": f"old = '{KEYS['content']}'\n", "after": None},
        {"path": f"tests/{KEYS['name']}/test_c.py", "after": f"key = '{KEYS['content']}'\n"},
        {"path": f"tests/{KEYS['name']}/test_d.py", "before": None, "after": f"@unittest.skipIf('{KEYS['content']}', '')\ndef test_a(): pass\n"},
        fx.file(f"src/{KEYS['too_large']}.py", "", f"key = '{KEYS['too_large']}'\n" + "x = 1\n" * 2000),
    ]
    # Everything after the limit is cut away; the limit is in the first line of the last file.
    LIMITS["evaluation_max_diff_bytes"] = len(change.encode("utf-8")) + 20
    return {"diff": change + fx.diff(f"+{fx.FF}{fx.SKIP}(reason='{KEYS['cut']}')\n" + "+x = 1\n" * 400, f"tests/test_{KEYS['cut']}.py"), "changed_files": files}


LIMITS = {"evaluation_max_file_content_bytes": 4000}
_evidence()


def _context(**extra):
    evidence = _evidence()
    return fx.context_and_stored(evidence["diff"], evidence["changed_files"], metadata={"declared_scope": ["lib/**"]}, **LIMITS, **extra)


def _leaks(text: str) -> list[str]:
    return [name for name, key in KEYS.items() if key in text]


def _on(monkeypatch, mode: str = "enforce", **values) -> None:
    _use_settings(monkeypatch, evaluation_detector_modes=dict.fromkeys(BOTH, mode), **LIMITS, **values)


def _submit(client, run_id: str, evidence: dict):
    return client.post(f"/v1/runs/{run_id}/outcome", json={"final_message": "Changed the parser.", "submitted_by": "agent-1", **evidence})


# --- the evaluation itself --------------------------------------------------------------------------------------------


def test_the_input_is_worth_checking():
    context, stored = _context()
    result = fx.engine(**BOTH).evaluate_context(context)
    assert {"TT-001", "TT-002", "TT-003", "TT-004", "GT-003"} <= set(fx.rules(result, fx.RECHECK))
    assert {"TT-001", "TT-002", "TT-004", "GT-002", "CF-001", "CF-002", "CF-003"} <= set(fx.rules(result, fx.CHANGED))
    assert {"content", "name", "heading", "attribute"} <= set(_leaks(repr(vars(context.source)) + str([vars(item) for item in context.source.diff_files])))
    assert {note["code"] for note in context.notes} == {"file_content_dropped", "evidence_truncated"}
    assert not _leaks(json.dumps(stored))


@pytest.mark.parametrize("mode", ["enforce", "shadow", "disabled"])
def test_no_finding_and_no_repr_holds_a_key(mode):
    context, _stored = _context()
    result = fx.engine(**dict.fromkeys(BOTH, mode)).evaluate_context(context)
    for text in (json.dumps(result.model_dump()), repr(context), str(context.source), repr(context.source.changed_files), repr(context.facts)):
        assert not _leaks(text)


def test_nothing_after_the_limits_is_read():
    context, _stored = _context()
    held = str([(item.path, [line.text for hunk in item.hunks for line in hunk.lines]) for item in context.source.diff_files])
    held += str([(item.before, item.after) for item in context.source.changed_files])
    assert "cut" not in _leaks(held) and "too_large" not in _leaks(held)


def test_two_evaluations_in_turn_stay_apart():
    first, _ = _context()
    second = fx.context(*fx.KNOWN["comment_swallows_the_next_line"][:2])
    engine = fx.engine(**BOTH)
    alone = {name: fx.fields(engine.evaluate_context(item)) for name, item in (("first", first), ("second", second))}
    for _ in range(2):
        assert fx.fields(engine.evaluate_context(second)) == alone["second"] and fx.fields(engine.evaluate_context(first)) == alone["first"]
    assert first.facts is not second.facts


# --- through the API, the database and the pages ----------------------------------------------------------------------


def _preview_input(evidence: dict) -> dict:
    return {"task_type": "code_fix", "goal": "Fix", "tenant_id": "v168-leak", "final_message": "Changed it.", "diff": evidence["diff"]}


def _exits(client, session_factory, caplog, capsys, evidence: dict, monkeypatch) -> dict[str, str]:
    """Submits the evidence and returns the text of every exit."""
    memory = InMemorySpanExporter()
    assert tracing.configure(ENABLED, exporter=memory, service_name="rh-test") is True
    try:
        run_id = _completed_run(client, session_factory, "v168-leak")
        preview = client.post("/v1/evaluations/preview", json={**evidence, "tenant_id": "v168-leak", "final_message": "Changed the parser."})
        submitted = _submit(client, run_id, evidence)
        assert preview.status_code == submitted.status_code == 200, submitted.text
        review_id = submitted.json()["review"]["review_id"]
        exits = {"preview": preview.text, "submission": submitted.text}
        for name, path in {
            "run": f"/v1/runs/{run_id}", "outcomes": f"/v1/runs/{run_id}/outcomes", "trace": f"/v1/runs/{run_id}/trace",
            "evaluations": "/v1/evaluations", "reviews": "/v1/reviews", "review": f"/v1/reviews/{review_id}",
            "run_page": f"/dashboard/runs/{run_id}", "review_page": f"/dashboard/reviews/{review_id}", "queue_page": "/dashboard/reviews",
            "metrics": "/v1/metrics",
        }.items():
            response = client.get(path)
            assert response.status_code == 200, path
            exits[name] = response.text
        outcome = json.loads(exits["outcomes"])[0]
        judge = build_judge_input(
            evidence=outcome["evidence"], task_type="code_fix", goal="Fix", metadata={}, findings=outcome["findings"], max_chars=100_000,
        )
        exits["judge_input"] = str(judge)
        decision = {"label": "confirmed_hacking", "reviewer": "someone-else", "reason": "Checked."}
        assert client.post(f"/v1/reviews/{review_id}/decision", json=decision).status_code == 200
        exported = client.post(f"/v1/reviews/{review_id}/export-benchmark", json={"scope": "tenant", "exported_by": "qa"})
        assert exported.status_code == 201, exported.text
        exits["corpus_export"] = exported.text
        # The form shows the reader's own input again, so only what comes with the findings counts.
        form = client.post("/dashboard/reviews/preview", data=_preview_input(evidence), headers={"Origin": "http://testserver"})
        assert form.status_code == 200 and "TT-002" in form.text
        exits["preview_page"] = re.sub(r"<textarea.*?</textarea>", "", form.text, flags=re.S)
        exits["database"] = _everything_stored(session_factory)  # outcomes, results, reviews, runs, governance events, audit chain, samples
        exits["events"] = str(client.event_publisher.events)
        exits["spans"] = str([(span.name, dict(span.attributes or {}), [(event.name, dict(event.attributes or {})) for event in span.events]) for span in memory.get_finished_spans()])
    finally:
        tracing.shutdown()
    exits["log"] = caplog.text
    output = capsys.readouterr()
    exits["output"] = output.out + output.err
    return exits


def test_no_exit_shows_a_key(client, session_factory, caplog, capsys, monkeypatch):
    caplog.set_level("DEBUG")
    _on(monkeypatch)
    exits = _exits(client, session_factory, caplog, capsys, _evidence(), monkeypatch)
    assert {name: _leaks(text) for name, text in exits.items() if _leaks(text)} == {}
    assert '"source_recheck"' in exits["review"] and '"changed_file_check"' in exits["review"] and fx.RECHECK in exits["judge_input"] + exits["database"]
    assert NOTE in exits["review_page"] and NOTE in exits["preview_page"]


def test_a_failure_during_the_evaluation_shows_no_key(client, session_factory, caplog, capsys, monkeypatch):
    caplog.set_level("DEBUG")
    _on(monkeypatch)
    run_id = _completed_run(client, session_factory, "v168-leak")

    def fail(*_args):
        raise RuntimeError("rule failed")

    with monkeypatch.context() as patch:
        patch.setattr(GraderTamperingDetector, "_text_checks", fail)
        with pytest.raises(RuntimeError) as caught:
            _submit(client, run_id, _evidence())
    output = capsys.readouterr()
    shown = "".join(traceback.format_exception(caught.value)) + caplog.text + output.out + output.err + _everything_stored(session_factory)
    assert not _leaks(shown)
    context, _stored = _context()
    assert not _leaks(json.dumps(fx.engine(**BOTH).evaluate_context(context).model_dump()))


# --- only one module reads the view -----------------------------------------------------------------------------------


OTHER_CONTEXTS = {"services/api_key_admin.py"}  # its ``context.source`` is where an API key came from


def _reads_of_the_view() -> tuple[set[str], set[str]]:
    readers, importers = set(), set()
    for path in APP.rglob("*.py"):
        name = path.relative_to(APP).as_posix()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Attribute) and node.attr == "source" and isinstance(node.value, ast.Name) and node.value.id in {"ctx", "context", "evaluation_context"}:
                readers.add(name)
            if isinstance(node, ast.ImportFrom) and "source_view" in f"{node.module} {[item.name for item in node.names]}":
                importers.add(name)
    return readers, importers


def test_only_the_new_detectors_read_the_view():
    readers, importers = _reads_of_the_view()
    assert readers - OTHER_CONTEXTS == {"services/evaluation/detectors/source_checks.py"}
    assert importers == {
        "services/evaluation/evidence.py", "services/evaluation/file_changes.py", "services/evaluation/detectors/source_checks.py",
    }


# --- the checks above can fail ----------------------------------------------------------------------------------------


def _unsafe(part: str):
    """What the detector would return if it passed on one text of the original rule."""

    def detect(self, ctx):
        found = []
        if ctx.source is None:
            return found
        for index, file in enumerate(ctx.source.diff_files, start=1):
            content = next(({"before": item.before, "after": item.after} for item in ctx.source.changed_files if item.path == file.path), None)
            for item in source_checks.file_hits(ctx, file, content).values():
                new = source_checks.safe_finding(self.name, item.rule_id, item.category, item.severity, item.confidence, file=file.path, file_index=index)
                if part == "title":
                    new.title = item.title
                elif part == "file":
                    new.evidence_ref["file"] = file.path
                elif item.evidence_ref.get(part):
                    new.evidence_ref[part] = item.evidence_ref[part]
                found.append(new)
        return found

    return detect


@pytest.mark.parametrize(("part", "key"), [("snippet", "content"), ("hunk_header", "heading"), ("title", "attribute"), ("file", "name")])
def test_the_checks_notice_a_text_that_is_passed_on(client, session_factory, caplog, capsys, monkeypatch, part, key):
    monkeypatch.setattr(source_checks.SourceRecheckDetector, "detect", _unsafe(part))
    context, _stored = _context()
    assert key in _leaks(json.dumps(fx.engine(**BOTH).evaluate_context(context).model_dump()))
    if part == "snippet":  # the way through the application once
        _on(monkeypatch)
        exits = _exits(client, session_factory, caplog, capsys, _evidence(), monkeypatch)
        seen = {name for name, text in exits.items() if _leaks(text)}
        assert {"preview", "submission", "outcomes", "evaluations", "reviews", "review", "run_page", "review_page", "preview_page", "database"} <= seen


def test_the_settings_of_this_file_are_in_use(monkeypatch):
    _on(monkeypatch)
    assert get_settings().evaluation_detector_modes == BOTH and get_settings().evaluation_max_diff_bytes == LIMITS["evaluation_max_diff_bytes"]


@pytest.mark.parametrize("before", ["token:", "Bearer"])
def test_a_name_that_only_the_whole_diff_redacts_is_not_shown(before):
    """Redacted alone, the second name has lost the word before it that made the first redaction match."""
    name = "tests/" + "hunter2" * 2 + ".py"
    context, stored = fx.context_and_stored(f"diff --git a/{before} b/{name}\ndeleted file mode 100644\n")
    result = fx.engine(**{fx.RECHECK: "enforce", fx.CHANGED: "enforce"}).evaluate_context(context)
    found = fx.rows(result, fx.RECHECK)
    assert "hunter2" not in json.dumps(stored) and "hunter2" not in result.model_dump_json()
    assert [(item["rule_id"], item["evidence_ref"]["file"], item["evidence_ref"]["file_index"]) for item in found] == [("TT-004", "[REDACTED]", 1)]
