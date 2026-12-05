"""Documented facts that drifted once (found 2026-12-05): tentative release numbers and the security policy.

The roadmap moved its tentative release numbers twice in November 2026 and a few sentences outside the release
table kept the old numbers; SECURITY.md still named `v1.5.x` as the supported series and offered an email channel
without an address. These tests tie those sentences to the single place that defines each fact. The Re-baseline
Notes of the roadmap keep the numbers of their time and are not checked.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REBASELINE_HEADING = "\n## Re-baseline Notes"
RELEASE = r"`(v\d+\.\d+\.\d+)`"


def _read(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def _roadmap_body() -> str:
    roadmap = _read("docs/roadmap.md")
    assert REBASELINE_HEADING in roadmap
    return roadmap.split(REBASELINE_HEADING, 1)[0]


def _table_rows() -> list[list[str]]:
    section = _roadmap_body().split("\n## Release Cadence & Timeline", 1)[1].split("\n## ", 1)[0]
    rows = [[cell.strip() for cell in line.strip("|").split("|")] for line in section.splitlines() if line.startswith("| `v")]
    assert rows, "release table not found"
    assert all(len(row) == 4 for row in rows), "release table columns changed"
    return rows


def _release_of(predicate) -> str:
    matches = [row[0].strip("`") for row in _table_rows() if predicate(row)]
    assert len(matches) == 1, matches
    return matches[0]


def _cited(pattern: str, *sources: str) -> list[str]:
    """Release numbers cited after a keyword, up to the end of the sentence."""
    found = [number for source in sources for number in re.findall(pattern + r"[^.\n]*?" + RELEASE, source)]
    assert found, f"no sentence matches {pattern!r}: update this test if the wording changed"
    return found


def test_open_ended_release_numbers_match_the_long_term_row():
    long_term = _release_of(lambda row: row[1].startswith("Long-Term"))
    assert long_term.endswith("+")
    found = re.findall(r"v\d+\.\d+\.\d+\+", _roadmap_body())
    assert found, "the roadmap no longer names an open-ended release"
    assert set(found) == {long_term}, f"docs/roadmap.md cites {sorted(set(found))}, the release table says {long_term}"


def test_oidc_release_number_matches_the_release_table():
    oidc_release = _release_of(lambda row: "OIDC single sign-on" in row[3])
    found = _cited("OIDC", _roadmap_body(), _read("docs/security.md"))
    assert set(found) == {oidc_release}, f"OIDC is cited for {sorted(set(found))}, the release table says {oidc_release}"


def test_multilingual_guard_release_number_matches_the_release_table():
    guard_release = _release_of(lambda row: "Multilingual Guard" in row[2])
    found = _cited(r"at the time, now", _roadmap_body()) + _cited("Semantic screening", _read("docs/security.md"))
    assert set(found) == {guard_release}, f"the guard theme is cited for {sorted(set(found))}, the release table says {guard_release}"


def test_security_policy_names_the_current_series_and_a_working_report_channel():
    version = tomllib.loads(_read("pyproject.toml"))["project"]["version"]
    major, minor = version.split(".")[:2]
    series = f"v{major}.{minor}"
    hint = f"SECURITY.md 'Supported Versions' must name the current series {series}.x (pyproject.toml is {version})"
    policy = _read("SECURITY.md")
    supported = [line for line in policy.splitlines() if ":white_check_mark:" in line]
    assert len(supported) == 1, hint
    assert f"`{series}.x`" in supported[0], hint
    unsupported = [line for line in policy.splitlines() if ":x:" in line]
    assert len(unsupported) == 1, hint
    assert f"`< {series}`" in unsupported[0], hint
    # The policy and the issue template promise the same single channel, and no channel without an address.
    template = _read(".github/ISSUE_TEMPLATE/security_vulnerability.md")
    for name, text in (("SECURITY.md", policy), ("the security issue template", template)):
        assert "/security/advisories/new" in text, f"{name} must link the private report form"
        assert "email" not in text.lower(), f"{name} offers an email channel; add the address here and to this test first"
