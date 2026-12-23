"""v1.6.6 D17, D7: what a tenant reader sees of the people and keys of the platform.

Tenant A (``aurora``) plays the platform: its ``admin`` key and the account ``root-pat`` act on tenant B (``borealis``),
whose keys and accounts read the answers. Every expected answer of a tenant reader is written out or derived from the
platform's answer to the same request, and the platform's answer is compared with the stored rows."""

from __future__ import annotations

import asyncio
import html as html_text
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import event as sa_event
from sqlalchemy import select

from app.core.config import get_settings
from app.models.access import DashboardUser
from app.models.finops import PricingCatalog, PricingChangeLog, PricingImportBatch
from app.models.governance_event import GovernanceEvent
from app.models.tenant import TenantApiKey
from app.services.actor_projection import DASHBOARD_LABELS
from app.services.api_key_admin import CASCADE_MAX_DEPTH, CASCADE_MAX_KEYS
from app.ui import security
from tests.auth_helpers import seed_db_api_key
from tests.conftest import legacy_governance_rows
from tests.v166_fixtures import (
    World,
    copied_session_factory,
    world_of,
    world_template,  # noqa: F401 - pytest fixture
)

ROOT = Path(__file__).resolve().parents[1]

FOREIGN = "key_aurora_admin"  # the platform's key: it belongs to tenant A
OWN = "key_borealis_tenant_admin"
PLATFORM_USER, OWN_USER = "root-pat", "bea"
EVENTS, SUMMARY = "/v1/governance/events", "/v1/governance/summary"
HOLDS, CHANGES = "/v1/legal-holds", "/v1/change-requests"
PRICES, ADMIN_PRICES = "/v1/pricing", "/v1/admin/finops/pricing"
IMPORTS, PRICE_CHANGES = f"{ADMIN_PRICES}/imports", f"{ADMIN_PRICES}/changes"
PAGE = "/dashboard/governance"
START = datetime(2026, 1, 1, tzinfo=timezone.utc)
# Nothing of this may be in an answer to tenant B. The bare username is only looked for where no free text holds it.
SECRETS = (FOREIGN, f"user:{PLATFORM_USER}", "usr_root")


@pytest.fixture
def session_factory(world_template):  # noqa: F811
    with copied_session_factory(world_template) as factory:
        yield factory


@pytest.fixture
def world(world_template, client, session_factory, monkeypatch):  # noqa: F811
    security.reset_denial_log()
    result = world_of(world_template, client, session_factory, monkeypatch)
    add(result,
        DashboardUser(user_id="usr_root", username=PLATFORM_USER, role="admin", tenant_id=None),
        DashboardUser(user_id="usr_bea", username=OWN_USER, role="tenant_admin", tenant_id=result.b.tenant_id))
    yield result
    get_settings.cache_clear()


def add(world: World, *rows: Any) -> None:
    async def scenario() -> None:
        async with world.session_factory() as session:
            session.add_all(rows)
            await session.commit()

    asyncio.run(scenario())


def expect(response, status: int = 200) -> Any:
    assert response.status_code == status, response.text[:600]
    return response.json()


def read(world: World, role: str, path: str) -> Any:
    """The answer to a reader of tenant B."""
    return expect(world.call(role, "GET", path, tenant=world.b))


def leaks(text: str, *more: str) -> list[str]:
    return [secret for secret in (*SECRETS, *more) if secret in text]


# --- governance events: API and page ------------------------------------------------------------------------------------

LABEL, USER = f"key:{FOREIGN}", f"user:{PLATFORM_USER}"
OWN_LABEL, OWN_USER_LABEL = f"key:{OWN}", f"user:{OWN_USER}"
# (user_id, reason, details) as stored -> (user_id, reason, details) for a reader of tenant B
CASES: list[tuple[tuple[str, str, dict], tuple[str, str, dict]]] = [
    # structured fields
    ((LABEL, "Key made.", {"key_id": "key_new", "actor_key_id": FOREIGN, "role": "viewer"}),
     ("platform", "Key made.", {"key_id": "key_new", "actor_key_id": "platform", "role": "viewer"})),
    ((USER, "Approved.", {"requested_by": LABEL, "decided_by": USER, "error_code": ""}),
     ("platform", "Approved.", {"requested_by": "platform", "decided_by": "platform", "error_code": ""})),
    ((LABEL, "Revoked.", {"cascade_of": FOREIGN}), ("platform", "Revoked.", {"cascade_of": "platform"})),
    (("cli", "Replaced.", {"replaces": FOREIGN, "name": "n"}), ("cli", "Replaced.", {"replaces": "platform", "name": "n"})),
    (("cli", "No such key.", {"replaces": "key_gone"}), ("cli", "No such key.", {"replaces": "platform"})),
    (("key:legacy", "By an environment key.", {"actor_key_id": "legacy"}),
     ("platform", "By an environment key.", {"actor_key_id": "platform"})),
    # own identities, nobody, end users
    ((OWN_LABEL, f"By {OWN_LABEL}.", {"actor_key_id": OWN, "cascade_of": OWN, "replaces": OWN, "requested_by": OWN_USER_LABEL}),
     (OWN_LABEL, f"By {OWN_LABEL}.", {"actor_key_id": OWN, "cascade_of": OWN, "replaces": OWN, "requested_by": OWN_USER_LABEL})),
    (("", "Authentication off.", {"actor_key_id": "", "decided_by": ""}), ("", "Authentication off.", {"actor_key_id": "", "decided_by": ""})),
    (("system:change_requests", "Expired.", {"requested_by": "system:x"}), ("system:change_requests", "Expired.", {"requested_by": "system:x"})),
    (("agent-7", "Quota of agent-7.", {"bucket": "user:agent-7:requests:202612240000", "used": 3, "list": [1, None, True]}),
     ("agent-7", "Quota of agent-7.", {"bucket": "user:agent-7:requests:202612240000", "used": 3, "list": [1, None, True]})),
    ((FOREIGN, "Quota.", {"bucket": f"user:{FOREIGN}:requests:202612240000"}),  # a run in the name of a platform key
     ("platform", "Quota.", {"bucket": "user:platform:requests:202612240000"})),
    (("legacy", "An end user called legacy.", {}), ("legacy", "An end user called legacy.", {})),
    ((PLATFORM_USER, f"An end user called {PLATFORM_USER}.", {}), (PLATFORM_USER, f"An end user called {PLATFORM_USER}.", {})),
    # other formats of the same actors
    ((FOREIGN, f"Sample retired by {FOREIGN}.", {}), ("platform", "Sample retired by platform.", {})),
    ((OWN, f"Sample retired by {OWN}.", {}), (OWN, f"Sample retired by {OWN}.", {})),
    ((f"api:{FOREIGN}", "judge profile p updated", {"actor": f"api:{FOREIGN}", "profile": "p"}),
     ("platform", "judge profile p updated", {"actor": "platform", "profile": "p"})),
    ((f"api:{OWN}", "judge profile p updated", {"actor": f"api:{OWN}"}), (f"api:{OWN}", "judge profile p updated", {"actor": f"api:{OWN}"})),
    (("api:legacy", "judge profile p updated", {}), ("platform", "judge profile p updated", {})),
    (("dashboard-admin", "Updated by dashboard-admin", {"actor": "dashboard"}), ("platform", "Updated by dashboard-admin", {"actor": "platform"})),
    (("tenant:aurora-v166", "x", {"requested_by": "tenant:aurora-v166"}), ("platform", "x", {"requested_by": "platform"})),
    (("tenant:borealis-v166", "x", {"target_ref": "tenant:borealis-v166"}), ("tenant:borealis-v166", "x", {"target_ref": "tenant:borealis-v166"})),
    # text: full labels always, a bare key ID only when a field names that key, a bare username never
    (("cli", f"By {USER}, {LABEL} and {OWN_USER_LABEL}.", {}), ("cli", f"By platform, platform and {OWN_USER_LABEL}.", {})),
    (("cli", f"asked @{USER} by-{USER} api-{LABEL} ...{USER} User:{PLATFORM_USER} KEY:{FOREIGN}", {}),
     ("cli", "asked @platform by-platform api-platform ...platform platform platform", {})),
    (("cli", f"Key:{OWN}, monkey:abc and super_user:kim", {}), ("cli", f"Key:{OWN}, monkey:abc and super_user:kim", {})),
    # a bare key ID is a whole word
    (("key_aurora_operator", "key_aurora_operator.v2 old-key_aurora_operator key_aurora_operator_x (key_aurora_operator)", {}),
     ("platform", "key_aurora_operator.v2 old-key_aurora_operator key_aurora_operator_x (platform)", {})),
    # a label that only a text names hides itself, not the same ID as a word: a tenant could ask for any ID that way
    (("cli", "By key:key_aurora_viewer, see key_aurora_viewer.", {}), ("cli", "By platform, see key_aurora_viewer.", {})),
    (("cli", f"role admin given by {PLATFORM_USER}", {"note": PLATFORM_USER}), ("cli", f"role admin given by {PLATFORM_USER}", {"note": PLATFORM_USER})),
    (("cli", "nested", {"execution": {"released_by": USER, "notes": [f"asked {LABEL}", {"changed_by": FOREIGN}]}}),
     ("cli", "nested", {"execution": {"released_by": "platform", "notes": ["asked platform", {"changed_by": "platform"}]}})),
    (("cli", "a list of actors", {"approved_by": [USER, "dashboard-admin", OWN_USER_LABEL]}),
     ("cli", "a list of actors", {"approved_by": ["platform", "platform", OWN_USER_LABEL]})),
    (("cli", "free text in an actor field", {"reviewer": f"release team ({USER})"}),
     ("cli", "free text in an actor field", {"reviewer": "release team (platform)"})),
    (("cli", "issuers", {"issued_by": FOREIGN, "of": {"issued_by": "dashboard:usr_root"}, "own": {"issued_by": "dashboard:usr_bea"}}),
     ("cli", "issuers", {"issued_by": "platform", "of": {"issued_by": "platform"}, "own": {"issued_by": "dashboard:usr_bea"}})),
]


@pytest.fixture
def events(world: World) -> World:
    with legacy_governance_rows():  # one row has no actor, as written while authentication was off
        add(world, *(
            GovernanceEvent(tenant_id=world.b.tenant_id, user_id=user_id, event_type=f"probe.{number}", decision="x", reason=reason,
                            details=details, created_at=START + timedelta(minutes=number))
            for number, ((user_id, reason, details), _) in enumerate(CASES)))
    return world


def triples(body: list[dict[str, Any]]) -> dict[str, tuple[str, str, dict]]:
    return {row["event_type"]: (row["user_id"], row["reason"], row["details"]) for row in body}


@pytest.mark.parametrize("role", ["viewer", "operator", "reviewer", "tenant_admin", "auditor", "finops_admin"])
def test_a_tenant_reader_sees_no_platform_identity_in_the_events(events: World, role):
    before = events.snapshot("governance_events")
    body = read(events, role, EVENTS)
    assert triples(body) == {f"probe.{number}": shown for number, (_, shown) in enumerate(CASES)}
    full = expect(events.call("admin", "GET", EVENTS, tenant=events.b))
    changed = {"user_id", "reason", "details"}
    strip = [{name: value for name, value in row.items() if name not in changed} for row in full]
    assert [{name: value for name, value in row.items() if name not in changed} for row in body] == strip
    assert read(events, role, f"{EVENTS}?event_type=probe.0") == [body[-1]]
    summary = read(events, role, SUMMARY)
    assert summary["recent_events"] == body[:10] and len(body) == len(CASES)
    assert leaks(json.dumps(body) + json.dumps(summary)) == []
    assert events.diff(before) == {}


@pytest.mark.parametrize("role", ["admin", "super_admin", None])
def test_the_platform_sees_the_events_as_stored(events: World, role):
    events.configure(AUTH_ENABLED="false" if role is None else "true")
    stored = {f"probe.{number}": row for number, (row, _) in enumerate(CASES)}
    query = f"?tenant_id={events.b.tenant_id}"  # these two endpoints answer for the tenant of the key
    body = expect(events.call(role, "GET", EVENTS + query, tenant=events.b))
    assert triples(body) == stored
    summary = expect(events.call(role, "GET", SUMMARY + query, tenant=events.b))
    assert summary["recent_events"] == body[:10]


def cells(row: str) -> list[str]:
    return [html_text.unescape(" ".join(re.sub(r"<[^>]+>", " ", cell).split())) for cell in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)]


def page_events(html: str) -> dict[str, tuple[str, str]]:
    section = html.split("<h2>Recent Governance Events ", 1)[1].split("</section>", 1)[0]
    rows = [cells(row) for row in section.split("<tr>")]
    return {row[2]: (row[1], row[5]) for row in rows if len(row) == 7}


def test_the_page_follows_the_rule_of_the_api(events: World, signed_in):
    newest = range(len(CASES) - 25, len(CASES))  # the page shows 25 events
    signed_in(role="auditor", tenant_id=events.b.tenant_id)
    page = events.client.get(PAGE).text
    assert page_events(page) == {f"probe.{n}": CASES[n][1][:2] for n in newest}
    assert leaks(page) == []
    signed_in(role="auditor")
    page = events.client.get(PAGE, params={"tenant_id": events.b.tenant_id}).text
    assert page_events(page) == {f"probe.{n}": CASES[n][0][:2] for n in newest}


@pytest.mark.parametrize(("editor", "shown"), [("dashboard-admin", "platform"), (FOREIGN, "platform"), (f"CI ({USER})", "CI (platform)"), ("CI", "CI")])
def test_the_policy_editor_follows_the_same_rule(world: World, signed_in, editor, shown):
    world.create("evaluation_policy", world.b, updated_by=editor)
    for tenant_id, expected in ((world.b.tenant_id, shown), (None, editor)):
        signed_in(role="auditor", tenant_id=tenant_id)
        section = world.client.get(PAGE).text.split('id="evaluation-policy"', 1)[1]
        assert [cells(row)[3] for row in section.split("<tr>")[2:]] == [expected]


def test_an_end_user_is_not_taken_for_an_actor(world: World):
    """Quota events carry the end user of the run; a real writer, not a row made here."""
    world.configure(TENANT_REQUEST_LIMIT_PER_MINUTE="1000", USER_REQUEST_LIMIT_PER_MINUTE="1")
    body = {"user_id": "agent.7@example", "task_type": "analysis", "prompt": "Analyze.", "goal": "Summarize", "allowed_tools": ["read_data"]}
    add_limit = {"tenant_id": world.b.tenant_id, **body}
    statuses = {world.call("operator", "POST", "/v1/agent/submit", tenant=world.b, json=add_limit).status_code for _ in range(80)}
    assert 429 in statuses
    events = [row for row in read(world, "viewer", EVENTS) if row["event_type"] == "user_request_quota_exceeded"]
    assert {(row["user_id"], re.sub("[0-9]{12}$", "<minute>", row["details"]["bucket"])) for row in events} == {
        ("agent.7@example", "user:agent.7@example:requests:<minute>")}


def test_every_fallback_name_of_the_dashboard_is_known():
    """What Dashboard writers record while sign-in is off, read from their source."""
    used = set()
    for path in (ROOT / "app" / "ui").rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        constants = dict(re.findall(r'^([A-Z_]+) = "([^"]+)"$', source, re.MULTILINE))
        for call in re.findall(r"(?<!def )actor_for\(request, ([^\n]+)", source):
            names = re.findall(r'"(dashboard[^"]*)"', call) or [constants[name] for name in re.findall(r"^([A-Z_]+)\b", call)]
            used.update(names)
    assert len(used) >= 5 and used <= DASHBOARD_LABELS


# --- the events the real writers store ----------------------------------------------------------------------------------


def test_the_two_writers_with_another_format_are_covered(world: World):
    """Both store events of the tenant ``default``; its own readers must not see the key of tenant A."""
    seed_db_api_key(world.session_factory, "rg_default-viewer", tenant_id="default", role="viewer", key_id="key_default_viewer")
    seed_db_api_key(world.session_factory, "rg_default-admin", tenant_id="default", role="admin", key_id="key_default_admin")
    world.configure(EVALUATION_JUDGE_PROFILES="{}", EVALUATION_JUDGE_PROFILES_FILE="")
    profile = {"name": "lab", "config": {"provider": "openai_compatible", "base_url": "http://localhost:1/v1", "model": "m"}}
    for headers in ({"X-API-Key": world.a.keys["admin"]}, {"X-API-Key": "rg_default-admin"}):
        sample = world.create("benchmark_sample", world.a, scope="global", tenant_id="*", corpus="global")
        expect(world.client.post(f"/v1/benchmark/samples/{sample.id}/retire", json={}, headers=headers))
        expect(world.client.post("/v1/evaluations/judge/profiles", json=profile, headers=headers), 201)
        profile = {**profile, "name": "lab2"}
    stored = {(row.user_id, row.event_type) for row in world.rows(GovernanceEvent, tenant_id="default")}
    types = ("evaluation.benchmark.retired", "evaluation.judge_profile.created")
    assert stored == {(who + key, kind) for key in (FOREIGN, "key_default_admin") for who, kind in zip(("key:", "api:"), types)}

    response = world.client.get(EVENTS, headers={"X-API-Key": "rg_default-viewer"})
    shown = sorted((row["user_id"], row["event_type"], row["details"].get("actor", "")) for row in expect(response))
    assert shown == sorted([
        ("platform", types[0], ""), ("platform", types[1], "platform"),
        ("key:key_default_admin", types[0], ""), ("api:key_default_admin", types[1], "api:key_default_admin"),  # its own tenant's key
    ])
    assert leaks(response.text) == []


def test_issuing_approving_and_cascading_name_nobody_of_the_platform(world: World, signed_in):
    """Every key event the platform writes into tenant B, read by B through the API and on the page."""
    keys = f"/v1/tenants/{world.b.tenant_id}/api-keys"
    root = expect(world.call("admin", "POST", f"/v1/tenants/{world.a.tenant_id}/api-keys", json={"name": "root", "role": "tenant_admin"}))
    child = expect(world.call("admin", "POST", keys, json={"name": "child", "role": "viewer"}))

    async def link(session):  # a platform key that was demoted after it issued a key of another tenant
        row = await session.scalar(select(TenantApiKey).where(TenantApiKey.key_id == child["key_id"]))
        row.issued_by_key_id = root["key_id"]
        await session.commit()

    run(world, link)
    pending = expect(world.call("admin", "POST", keys, json={"name": "wide", "role": "admin"}), 202)
    signed_in(role="admin", username="root-kim")
    done = world.client.post(f"/dashboard/change-requests/{pending['change_request']['change_id']}/approve", follow_redirects=False)
    assert "approved%20and%20executed" in done.headers["location"]
    revoke = f"/v1/tenants/{world.a.tenant_id}/api-keys/{root['key_id']}/revoke"
    expect(world.call("admin", "POST", revoke, json={"cascade": True}))

    stored = {row.event_type + row.reason: row for row in world.rows(GovernanceEvent, tenant_id=world.b.tenant_id)}
    named = [row.details.get(name) for row in stored.values() for name in ("actor_key_id", "requested_by", "cascade_of")]
    assert {FOREIGN, f"key:{FOREIGN}", root["key_id"]} <= set(named)  # the writers did store them
    for role in ("viewer", "tenant_admin"):
        response = world.call(role, "GET", EVENTS, tenant=world.b)
        assert leaks(response.text, "root-kim", root["key_id"]) == []
        assert len(expect(response)) == len(stored) == 3
        for row in response.json():
            details = stored[row["event_type"] + row["reason"]].details
            hidden = {name: "platform" for name in ("actor_key_id", "requested_by", "cascade_of") if details.get(name)}
            assert (row["user_id"], row["details"]) == ("platform", {**details, **hidden})
    signed_in(role="tenant_admin", tenant_id=world.b.tenant_id)
    page = world.client.get(PAGE).text
    assert leaks(page, "root-kim", root["key_id"]) == [] and {user for user, _ in page_events(page).values()} == {"platform"}


def run(world: World, step) -> Any:
    async def scenario():
        async with world.session_factory() as session:
            return await step(session)

    return asyncio.run(scenario())


# --- prices -------------------------------------------------------------------------------------------------------------

SERVER_PATH = "/srv/platform/prices/contract.yaml"
PRICE_READERS = {
    PRICES: ("viewer", "operator", "auditor", "reviewer", "tenant_admin", "finops_admin"),
    ADMIN_PRICES: ("reviewer", "tenant_admin", "finops_admin"),
}
FINOPS_READERS = PRICE_READERS[ADMIN_PRICES]
# created_by / updated_by / changed_by as stored -> as tenant B reads it
WRITERS = {
    LABEL: "platform", USER: "platform", "key:key_gone": "platform", "dashboard-finops-admin": "platform", OWN_LABEL: OWN_LABEL,
    OWN_USER_LABEL: OWN_USER_LABEL, "system": "system", "release team": "release team", "": "",
}


@pytest.fixture
def prices(world: World) -> World:
    rows: list[Any] = []
    for number, writer in enumerate(WRITERS):
        rows.append(PricingCatalog(
            pricing_id=f"price_{number}", provider="openai", resource_type="model", price_unit="per_1m_tokens", unit_price=1,
            scope_type="system_default", created_by=writer, updated_by=writer, change_reason=f"asked by {USER}",
            metadata_payload={"notes": f"seen by {LABEL}", "ticket": "OPS-1"}))
        rows.append(PricingChangeLog(change_id=f"pcl_{number}", pricing_id_old="", pricing_id_new=f"price_{number}", change_type="create",
                                     changed_by=writer, change_reason=f"asked by {USER}"))
        rows.append(PricingImportBatch(
            import_batch_id=f"pib_{number}", source_file_name=SERVER_PATH, source_file_hash="0" * 64, import_mode="apply", status="applied",
            created_by=writer, summary={"valid_rows": 2, "source_file_name": SERVER_PATH, "status": "applied"}, error_details={}))
    add(world, *rows)
    return world


def hide_price(row: dict[str, Any], role: str) -> dict[str, Any]:
    metadata = {"notes": "seen by platform", "ticket": "OPS-1"} if role == "finops_admin" else {}  # the role that maintains prices
    return {**row, "created_by": WRITERS[row["created_by"]], "updated_by": WRITERS[row["updated_by"]], "metadata": metadata,
            "change_reason": "asked by platform"}


def hide_change(row: dict[str, Any], role: str) -> dict[str, Any]:
    return {**row, "changed_by": WRITERS[row["changed_by"]], "change_reason": "asked by platform"}


def hide_import(row: dict[str, Any], role: str) -> dict[str, Any]:
    return {**row, "created_by": WRITERS[row["created_by"]], "source_file_name": "", "summary": {**row["summary"], "source_file_name": ""}}


@pytest.mark.parametrize(
    ("path", "single", "hide", "roles"),
    [
        (PRICES, "", hide_price, PRICE_READERS[PRICES]),
        (ADMIN_PRICES, "pricing_id", hide_price, FINOPS_READERS),
        (PRICE_CHANGES, "", hide_change, FINOPS_READERS),
        (IMPORTS, "import_batch_id", hide_import, FINOPS_READERS),
    ],
    ids=["catalog", "admin catalog", "changes", "imports"],
)
def test_prices_name_nobody_of_the_platform(prices: World, path, single, hide, roles):
    before = prices.snapshot()
    full = expect(prices.call("admin", "GET", path))
    assert len(full) == len(WRITERS)
    for role in roles:
        response = prices.call(role, "GET", path, tenant=prices.b)
        assert expect(response) == [hide(row, role) for row in full], role
        assert leaks(response.text, SERVER_PATH, "key_gone") == [], role
        if single:
            for row in full:
                assert read(prices, role, f"{path}/{row[single]}") == hide(row, role), role
    if single:
        assert [expect(prices.call("admin", "GET", f"{path}/{row[single]}")) for row in full] == full
    assert prices.diff(before) == {}


def test_a_price_sent_back_as_it_was_read_loses_nothing(prices: World):
    """``finops_admin`` maintains the catalog. Its answers to a change follow the rule of the list."""
    path = f"{ADMIN_PRICES}/price_1"
    sent = read(prices, "finops_admin", path)
    writer = f"key:{prices.b.key_ids['finops_admin']}"
    names = ("unit_price", "metadata", "updated_by")
    changed = prices.call("finops_admin", "PATCH", path, tenant=prices.b, json={**{name: sent[name] for name in names}, "unit_price": "2"})
    assert (expect(changed)["created_by"], changed.json()["updated_by"], changed.json()["metadata"]) == ("platform", writer, sent["metadata"])
    disabled = prices.call("finops_admin", "POST", f"{path}/disable", tenant=prices.b)
    assert expect(disabled)["created_by"] == "platform"
    assert leaks(changed.text + disabled.text) == []
    stored = expect(prices.call("admin", "GET", path))
    assert (stored["created_by"], stored["updated_by"], stored["metadata"]["ticket"]) == (USER, writer, "OPS-1")
    assert {row.changed_by for row in prices.rows(PricingChangeLog, pricing_id_old="price_1")} == {writer}


@pytest.mark.parametrize("role", ["admin", "super_admin", None])
def test_the_platform_sees_the_prices_as_stored(prices: World, role):
    prices.configure(AUTH_ENABLED="false" if role is None else "true")
    metadata = {"notes": f"seen by {LABEL}", "ticket": "OPS-1"}
    for path in (PRICES, ADMIN_PRICES):
        rows = expect(prices.call(role, "GET", path))
        assert {(row["created_by"], row["updated_by"]) for row in rows} == {(writer, writer) for writer in WRITERS}
        assert all(row["metadata"] == metadata and row["change_reason"] == f"asked by {USER}" for row in rows)
    assert {row["changed_by"] for row in expect(prices.call(role, "GET", PRICE_CHANGES))} == set(WRITERS)
    imports = expect(prices.call(role, "GET", IMPORTS))
    assert {row["created_by"] for row in imports} == set(WRITERS)
    assert {(row["source_file_name"], row["summary"]["source_file_name"]) for row in imports} == {(SERVER_PATH, SERVER_PATH)}


# --- legal holds and change requests --------------------------------------------------------------------------------------


def test_legal_holds_name_nobody_of_the_platform(world: World):
    world.create("legal_hold", world.b, hold_id="lh_1", created_by=LABEL, status="released", released_by=USER,
                 reason=f"asked by {USER}", release_reason=f"done, see {LABEL}.")
    world.create("legal_hold", world.b, hold_id="lh_2", created_by=OWN_LABEL, reason=f"told {PLATFORM_USER}")
    world.create("legal_hold", world.b, hold_id="lh_3", created_by="dashboard-admin")
    full = {row["hold_id"]: row for row in expect(world.call("admin", "GET", HOLDS, tenant=world.b))}
    assert (full["lh_1"]["created_by"], full["lh_1"]["released_by"], full["lh_1"]["release_reason"]) == (LABEL, USER, f"done, see {LABEL}.")
    expected = {
        "lh_1": {**full["lh_1"], "created_by": "platform", "released_by": "platform", "reason": "asked by platform",
                 "release_reason": "done, see platform."},
        "lh_2": full["lh_2"],  # an own actor, and a bare username in a text
        "lh_3": {**full["lh_3"], "created_by": "platform"},
    }
    before = world.snapshot()
    for role in ("viewer", "operator", "tenant_admin", "auditor"):
        response = world.call(role, "GET", HOLDS, tenant=world.b)
        assert {row["hold_id"]: row for row in expect(response)} == expected and leaks(response.text) == []
    assert world.diff(before) == {}


def test_change_requests_name_nobody_of_the_platform(world: World):
    policy = {"tenant_id": world.b.tenant_id, "protected_paths": ["x/**"], "updated_by": LABEL}
    one = world.create("change_request", world.b, requested_by=LABEL, decided_by=USER, status="failed", payload=policy,
                       requested_reason=f"for {USER}", decision_reason=f"agreed with {LABEL}", error_code="x",
                       result={"requester": {"actor": LABEL}, "error": {"code": "x", "message": f"refused for {USER}"}}).id
    two = world.create("change_request", world.b, requested_by=OWN_LABEL, decided_by="", action="legal_hold.release", status="executed",
                       payload={"hold_id": "lh_1", "release_reason": "ok"}, result={"execution": {"hold_id": "lh_1", "released_by": USER}}).id
    path = f"{CHANGES}?tenant_id={world.b.tenant_id}"
    full = {row["change_id"]: row for row in expect(world.call("admin", "GET", path))["change_requests"]}
    assert (full[one]["requested_by"], full[one]["decided_by"], full[one]["payload"]["updated_by"]) == (LABEL, USER, LABEL)
    expected = {
        one: {**full[one], "requested_by": "platform", "decided_by": "platform", "payload": {**policy, "updated_by": "platform"},
              "requested_reason": "for platform", "decision_reason": "agreed with platform",
              "error": {"code": "x", "message": "refused for platform"}},
        two: {**full[two], "execution": {"hold_id": "lh_1", "released_by": "platform"}},
    }
    before = world.snapshot()
    for role in ("viewer", "operator", "tenant_admin", "auditor"):
        response = world.call(role, "GET", CHANGES, tenant=world.b)
        body = expect(response)
        assert {row["change_id"]: row for row in body["change_requests"]} == expected and body["count"] == 2
        assert leaks(response.text) == []
        for change_id in (one, two):
            assert read(world, role, f"{CHANGES}/{change_id}") == expected[change_id]
            assert expect(world.call("admin", "GET", f"{CHANGES}/{change_id}")) == full[change_id]
    assert world.diff(before) == {}


# --- one lookup per answer ----------------------------------------------------------------------------------------------


def owner_queries(world: World, call) -> int:
    """SELECTs on the two owner tables while ``call`` runs."""
    seen: list[str] = []

    def record(_conn, _cursor, statement, *_rest) -> None:
        if statement.startswith("SELECT") and re.search(r"FROM (tenant_api_keys|dashboard_users)\b", statement):
            seen.append(statement)

    engine = world.session_factory.kw["bind"].sync_engine
    sa_event.listen(engine, "before_cursor_execute", record)
    try:
        assert call().status_code == 200
    finally:
        sa_event.remove(engine, "before_cursor_execute", record)
    return len(seen)


@pytest.mark.parametrize("path", [EVENTS, SUMMARY, HOLDS, CHANGES, PRICES, ADMIN_PRICES, IMPORTS, PRICE_CHANGES])
def test_an_answer_looks_the_owners_up_once(prices: World, path):
    """One query for keys and one for accounts, however many rows; authentication itself reads the caller's key."""
    for number in range(4):
        actor = LABEL if number % 2 else USER
        prices.create("legal_hold", prices.b, created_by=actor)
        prices.create("change_request", prices.b, requested_by=actor)
        add(prices, GovernanceEvent(tenant_id=prices.b.tenant_id, user_id=actor, event_type="probe", decision="x", reason=f"by {actor}"))
    tenant = owner_queries(prices, lambda: prices.call("tenant_admin", "GET", path, tenant=prices.b))
    platform = owner_queries(prices, lambda: prices.call("admin", "GET", path, tenant=prices.b))
    assert tenant - platform == 2


def test_a_text_full_of_labels_does_not_break_the_answer(world: World):
    """More labels than one query may have parameters: those that are not looked up stay hidden."""
    text = " ".join(f"user:u{number}" for number in range(40_000))
    add(world, GovernanceEvent(tenant_id=world.b.tenant_id, user_id=LABEL, event_type="probe", decision="x", reason=text))
    [row] = read(world, "viewer", EVENTS)
    assert row["user_id"] == "platform" and set(row["reason"].split()) == {"platform"}


# --- the key table of the page ------------------------------------------------------------------------------------------

DAY = timedelta(days=1)


def key_rows(html: str) -> dict[str, list[str]]:
    """``{key name: cells}``: name 1, expiry 6, issuer 7, issued keys 8."""
    table = html.split("<h2>API Keys ", 1)[1].split("</section>", 1)[0]
    rows = [cells(row) for row in table.split("<tr>")]
    return {row[1]: row for row in rows if len(row) == 11}


def key_page(world: World, signed_in, tenant_id: str | None, role: str = "auditor") -> str:
    signed_in(role=role, tenant_id=tenant_id)
    response = world.client.get(PAGE, params={"tenant_id": world.b.tenant_id})
    assert response.status_code == 200
    return response.text


def named_key(world: World, name: str, tenant=None, **columns: Any) -> str:
    world.create("api_key", tenant or world.b, key_id=f"key_{name}", name=name, key_hash=f"hash-{name}", **columns)
    return f"key_{name}"


def test_the_key_table_shows_expiry_issuer_and_issued_keys(world: World, signed_in):
    later, past = datetime.now(timezone.utc) + 9 * DAY, datetime.now(timezone.utc) - DAY
    issuers = {
        "by_own_key": (OWN, OWN), "by_platform_key": (FOREIGN, "platform"), "by_gone_key": ("key_gone", "platform"),
        "by_env": ("env", "platform"), "by_cli": ("cli", "cli"), "by_nobody": ("auth_disabled", "auth_disabled"),
        "by_root": ("dashboard:usr_root", "platform"), "by_bea": ("dashboard:usr_bea", "dashboard:usr_bea"),
        "by_unknown": (None, "not recorded | 未記錄"),
    }
    for name, (issuer, _) in issuers.items():
        named_key(world, name, issued_by_key_id=issuer)
    named_key(world, "later", expires_at=later)
    named_key(world, "past", expires_at=past)
    named_key(world, "wide", role="admin")
    named_key(world, "wide_later", role="super_admin", expires_at=later)
    named_key(world, "wide_revoked", role="admin", revoked=True, status="revoked")
    named_key(world, "elsewhere", world.a, issued_by_key_id=OWN)  # issued by a key of B for tenant A

    before = world.snapshot("tenant_api_keys", "governance_events")
    own_page, full_page = key_page(world, signed_in, world.b.tenant_id), key_page(world, signed_in, None)
    own, full = key_rows(own_page), key_rows(full_page)
    assert {name: own[name][7] for name in issuers} == {name: shown for name, (_, shown) in issuers.items()}
    assert {name: full[name][7] for name in issuers} == {name: issuer or shown for name, (issuer, shown) in issuers.items()}
    assert leaks(own_page, "key_gone", "elsewhere", world.a.tenant_id) == []

    issuer_name = "test tenant_admin key"  # the name ``seed_db_api_key`` gives the key OWN
    assert own[issuer_name][8] == "1 key_by_own_key by_own_key (viewer, active)"
    assert full[issuer_name][8] == ("2 key_by_own_key by_own_key (viewer, active) "
                                    f"key_elsewhere elsewhere (viewer, active, {world.a.tenant_id})")
    assert own["by_own_key"][8] == full["by_own_key"][8] == "0"

    for rows, html in ((own, own_page), (full, full_page)):
        assert rows["later"][6].startswith(later.strftime("%Y-%m-%d %H:%M:%S")) and "Expired" not in rows["later"][6]
        assert rows["past"][6].endswith("Expired | 已到期")
        assert {name for name, row in rows.items() if "No expiry | 無期限" in row[6]} == rows.keys() - {"later", "past", "wide_later"}
        marked = {cells(row)[1] for row in html.split("<tr>") if 'data-testid="api-key-no-expiry"' in row}
        assert marked == {"wide", "test admin key", "test super_admin key"}
    after = world.diff(before)
    assert after.keys() <= {"governance_events"} and "tenant_api_keys" not in after


def test_a_long_list_of_issued_keys_is_cut_but_counted(world: World, signed_in):
    add(world, *(TenantApiKey(key_id=f"key_n{n:02d}", tenant_id=world.b.tenant_id, name=f"n{n:02d}", key_prefix="rg_", key_hash=f"h{n}",
                              role="viewer", status="active", issued_by_key_id=OWN) for n in range(52)))
    cell = key_rows(key_page(world, signed_in, world.b.tenant_id))["test tenant_admin key"][8]
    assert cell.startswith("52 key_n00") and "key_n49" in cell and "key_n50" not in cell and cell.endswith("and 2 more | 其餘未列出")


def test_the_page_looks_the_owners_up_once(world: World, signed_in):
    def queries() -> int:
        return owner_queries(world, lambda: world.client.get(PAGE))

    signed_in(role="tenant_admin", tenant_id=world.b.tenant_id)
    named_key(world, "first", issued_by_key_id=FOREIGN)
    few = queries()
    for number in range(5):
        named_key(world, f"more_{number}", issued_by_key_id=FOREIGN if number % 2 else "dashboard:usr_root")
        add(world, GovernanceEvent(tenant_id=world.b.tenant_id, user_id=USER, event_type="probe", decision="x", reason=f"by {LABEL}"))
    # The accounts are looked up by name and by ID; both appear only now. Nothing grows with the rows.
    assert queries() - few <= 2
    many = queries()
    for number in range(5, 15):
        named_key(world, f"more_{number}", issued_by_key_id=FOREIGN if number % 2 else "dashboard:usr_root")
    assert queries() == many


# --- revoking with the issued keys --------------------------------------------------------------------------------------


def revoke(world: World, key_id: str, **data: str):
    return world.client.post(f"{PAGE}/tenants/{world.b.tenant_id}/api-keys/{key_id}/revoke", data=data, follow_redirects=False)


def revoked(world: World) -> set[str]:
    return {row.key_id for row in world.rows(TenantApiKey, revoked=True)}


def chain(world: World) -> None:
    named_key(world, "top")
    named_key(world, "middle", issued_by_key_id="key_top")
    named_key(world, "bottom", issued_by_key_id="key_middle")


@pytest.mark.parametrize("role", ["tenant_admin", "admin"])
def test_the_checkbox_revokes_the_issued_keys_too(world: World, signed_in, role):
    chain(world)
    page = key_page(world, signed_in, world.b.tenant_id if role == "tenant_admin" else None, role)
    form = page.split("/api-keys/key_top/revoke", 1)[1].split("</form>", 1)[0]
    assert '<input type="checkbox" name="cascade" value="true" data-testid="api-key-cascade">' in form
    assert "Also revoke keys it issued | 一併撤銷由它發出的金鑰" in form
    response = revoke(world, "key_top", cascade="true")
    assert (response.status_code, response.headers["location"]) == (303, f"{PAGE}?tenant_id={world.b.tenant_id}")
    assert revoked(world) == {"key_top", "key_middle", "key_bottom"}
    events = world.rows(GovernanceEvent, event_type="api_key.revoked")
    assert [(row.details["key_id"], row.details.get("cascade_of")) for row in events] == [
        ("key_top", None), ("key_middle", "key_top"), ("key_bottom", "key_top")]


@pytest.mark.parametrize("data", [{}, {"cascade": ""}, {"cascade": "false"}])
def test_without_the_checkbox_only_the_named_key_is_revoked(world: World, signed_in, data):
    chain(world)
    signed_in(role="tenant_admin", tenant_id=world.b.tenant_id)
    assert revoke(world, "key_top", **data).status_code == 303
    assert revoked(world) == {"key_top"} and len(world.rows(GovernanceEvent, event_type="api_key.revoked")) == 1


@pytest.mark.parametrize("code", ["cascade_too_large", "cascade_scope_conflict"])
def test_a_refused_cascade_is_explained_and_revokes_nothing(world: World, signed_in, code):
    chain(world)
    if code == "cascade_scope_conflict":
        named_key(world, "hidden", world.a, issued_by_key_id="key_bottom")
    else:
        issuer = "key_bottom"
        for number in range(CASCADE_MAX_DEPTH):
            issuer = named_key(world, f"level_{number}", issued_by_key_id=issuer)
    signed_in(role="tenant_admin", tenant_id=world.b.tenant_id)
    before = world.snapshot("tenant_api_keys", "governance_events")
    response = revoke(world, "key_top", cascade="true")
    assert (response.status_code, response.headers["location"]) == (303, f"{PAGE}?tenant_id={world.b.tenant_id}&error={code}")
    assert world.diff(before) == {}
    page = world.client.get(response.headers["location"]).text
    shown = html_text.unescape(page.split('data-testid="api-key-error">', 1)[1].split("</div>", 1)[0])
    assert shown.startswith(f"{code}: ") and "nothing was revoked" in shown and "未撤銷任何金鑰" in shown
    if code == "cascade_too_large":
        assert str(CASCADE_MAX_KEYS) in shown and str(CASCADE_MAX_DEPTH) in shown
    assert "key_hidden" not in page and world.a.tenant_id not in page


# --- the change request page --------------------------------------------------------------------------------------------


def test_the_change_request_page_follows_the_rule_of_the_api(world: World, signed_in):
    world.create("change_request", world.b, requested_by=LABEL, decided_by=USER, status="failed", error_code="x",
                 payload={"tenant_id": world.b.tenant_id, "updated_by": LABEL}, requested_reason=f"for {USER}")
    world.create("change_request", world.b, requested_by=OWN_USER_LABEL, decided_by="", status="pending", requested_reason="ours")
    before = world.snapshot("change_requests")
    signed_in(role="auditor", tenant_id=world.b.tenant_id)
    own = html_text.unescape(world.client.get("/dashboard/change-requests").text)
    assert own.count('data-testid="change-request-row"') == 2 and leaks(own) == []
    assert "<td>platform<div" in own and "for platform" in own and '"updated_by": "platform"' in own and OWN_USER_LABEL in own
    signed_in(role="auditor", tenant_id=None)
    full = html_text.unescape(world.client.get("/dashboard/change-requests").text)
    assert f"<td>{LABEL}<div" in full and f"<td>{USER}<div" in full and f"for {USER}" in full and f'"updated_by": "{LABEL}"' in full
    assert world.diff(before) == {}
