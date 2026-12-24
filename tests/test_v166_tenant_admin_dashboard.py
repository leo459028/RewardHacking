"""v1.6.6 P2a: the Governance key page for tenant administrators (D6, D7).

A tenant-bound ``tenant_admin`` lists, issues and revokes the keys of its own tenant. The page after a GET and the two
pages that show a new key are read as whole HTML: nothing of the other tenant may be in them. Every refusal is checked
against the database in a new session: no new key, no changed key, no new tenant, no key event."""

from __future__ import annotations

import ast
import asyncio
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import select

from app.models.access import ChangeRequest, DashboardSession, DashboardUser
from app.models.agent_run import AgentRun
from app.models.evaluation_review import TenantEvaluationPolicy
from app.models.governance_event import GovernanceEvent
from app.models.tenant import Tenant, TenantApiKey
from app.services import actor_projection, auth
from app.services.access import permissions
from app.services.api_key_admin import ApiKeyActor, issue_api_key, load_actor_tenants
from app.ui import security

OWN = "t-alpha"
OTHER = "t-bravo"
DELEGABLE = ("viewer", "operator", "reviewer", "tenant_admin", "end_user")
PLATFORM_ROLES = ("admin", "super_admin")
DOMAIN_ROLES = ("finops_admin", "auditor")
ALL_ROLES = (*DELEGABLE, *PLATFORM_ROLES, *DOMAIN_ROLES)
# Every text only the other tenant has: tenant id, display name, policy, key ids, key names and event reasons.
FOREIGN = ("bravo", "Bravo")

PAGE = "/dashboard/governance"
FORM = f"{PAGE}/api-keys"


def _path(tenant_id: str) -> str:
    return f"{PAGE}/tenants/{tenant_id}/api-keys"


def _revoke_path(tenant_id: str, key_id: str) -> str:
    return f"{_path(tenant_id)}/{key_id}/revoke"


def _own_key(role: str) -> str:
    return f"key_alpha_{role}"


def _foreign_key(role: str) -> str:
    return f"key_bravo_{role}"


@pytest.fixture(autouse=True)
def _fresh_denial_log():
    security.reset_denial_log()
    yield
    security.reset_denial_log()


def _db(session_factory, fn):
    async def run():
        async with session_factory() as session:
            return await fn(session)

    return asyncio.run(run())


@pytest.fixture
def seeded(session_factory):
    """Two tenants, each with one active key per role, one run, one evaluation policy and one
    governance event."""

    async def seed(session):
        for tenant_id, word in ((OWN, "alpha"), (OTHER, "bravo")):
            session.add(Tenant(tenant_id=tenant_id, display_name=f"{word.title()} Secret Corp", status="active"))
            session.add(TenantEvaluationPolicy(tenant_id=tenant_id, protected_paths=[f"{word}-grader/**"], updated_by=f"ci of {word}"))
            session.add(GovernanceEvent(tenant_id=tenant_id, user_id="cli", event_type="tenant.updated", decision="updated",
                                        reason=f"{word} event"))
            session.add(AgentRun(run_id=f"run-{word}", tenant_id=tenant_id, user_id="agent", task_type="analysis", prompt="p", goal="g",
                                 decision_reason="", status="queued"))
            for role in ALL_ROLES:
                key_id = f"key_{word}_{role}"
                session.add(TenantApiKey(key_id=key_id, tenant_id=tenant_id, name=f"{word} {role} name", key_prefix="rg_abcde",
                                         key_hash=auth.hash_api_key(key_id), role=role, status="active", revoked=False))
        await session.commit()

    _db(session_factory, seed)
    return session_factory


def _snapshot(session_factory):
    """Tenants, keys and every event except ``access.denied``, read in a new session."""

    async def read(session):
        tenants = (await session.scalars(select(Tenant).order_by(Tenant.id))).all()
        keys = (await session.scalars(select(TenantApiKey).order_by(TenantApiKey.id))).all()
        events = (await session.scalars(select(GovernanceEvent).order_by(GovernanceEvent.id))).all()
        return (
            [(t.tenant_id, t.display_name, t.status) for t in tenants],
            [(k.key_id, k.tenant_id, k.name, k.role, k.status, k.revoked, k.revoked_at) for k in keys],
            [(e.tenant_id, e.user_id, e.event_type, e.reason) for e in events if e.event_type != "access.denied"],
        )

    return _db(session_factory, read)


def _new_keys(session_factory) -> list[TenantApiKey]:
    async def read(session):
        keys = (await session.scalars(select(TenantApiKey).order_by(TenantApiKey.id))).all()
        return [key for key in keys if not key.key_id.startswith(("key_alpha_", "key_bravo_"))]

    return _db(session_factory, read)


def _key(session_factory, key_id: str) -> TenantApiKey:
    return _db(session_factory, lambda s: s.scalar(select(TenantApiKey).where(TenantApiKey.key_id == key_id)))


def _events(session_factory, event_type: str) -> list[GovernanceEvent]:
    async def read(session):
        return list((await session.scalars(select(GovernanceEvent).where(GovernanceEvent.event_type == event_type))).all())

    return _db(session_factory, read)


def _error(response) -> tuple[int, str]:
    return response.status_code, response.json()["error"]["code"]


def _offered(html: str) -> list[str]:
    options = html.split('data-testid="api-key-role"', 1)[1].split("</select>", 1)[0]
    return re.findall(r'<option value="([^"]*)"', options)


def _revocable(html: str) -> set[tuple[str, str]]:
    return set(re.findall(r'action="/dashboard/governance/tenants/([^/"]+)/api-keys/([^/"]+)/revoke"', html))


def _key_table(html: str) -> str:
    return html.split("<h2>API Keys ", 1)[1].split("</section>", 1)[0]


def _creators(html: str) -> dict[str, tuple[str, str]]:
    """``{key name: (data-creator-kind, shown text)}`` of the key table."""
    result = {}
    for row in _key_table(html).split("<tr>"):
        if "data-creator-kind" not in row:
            continue  # the header, or "No API keys found"
        name = re.findall(r"<td>(.*?)</td>", row)[1]
        kind, cell = re.search(r'data-creator-kind="([^"]*)">(.*?)</td>', row, re.S).groups()
        result[name] = (kind, re.sub(r"<[^>]+>", "", cell).strip())
    return result


def _open(client, page: str):
    """One of the three pages of the one page builder."""
    if page == "get":
        return client.get(PAGE)
    return client.post(FORM if page == "form" else _path(OWN), data={"tenant_id": OWN, "name": "fresh", "role": "viewer"})


three_pages = pytest.mark.parametrize("page", ["get", "form", "path"])
both_posts = pytest.mark.parametrize("path", [FORM, _path(OWN)], ids=["form", "path"])


# --- what the page shows ----------------------------------------------------------------------------------------------


def test_permission_table_gives_key_view_and_manage_to_tenant_admin():
    assert permissions.PERMISSIONS["api_keys.view"] == {"admin", "tenant_admin", "auditor"}
    assert permissions.PERMISSIONS["api_keys.manage"] == {"admin", "tenant_admin"}
    assert permissions.requires_step_up("api_keys.manage")


@three_pages
def test_no_page_shows_anything_of_another_tenant(client, signed_in, seeded, page):
    signed_in(role="tenant_admin", tenant_id=OWN)
    response = _open(client, page)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    html = response.text
    assert [word for word in FOREIGN if word in html] == []
    assert "Alpha Secret Corp" in html and "alpha-grader/**" in html and "alpha event" in html
    assert 'href="/dashboard/runs/run-alpha"' in html
    # Every key of the own tenant is listed, those the platform manages too; only the others have a revoke button.
    names = {f"alpha {role} name" for role in ALL_ROLES} | ({"fresh"} if page != "get" else set())
    assert set(_creators(html)) == names
    expected = {(OWN, _own_key(role)) for role in DELEGABLE} | {(OWN, key.key_id) for key in _new_keys(seeded)}
    assert _revocable(html) == expected
    assert _key_table(html).count('data-testid="api-key-platform-managed"') == len(PLATFORM_ROLES + DOMAIN_ROLES)
    assert _offered(html) == list(DELEGABLE)


@three_pages
def test_a_platform_admin_still_sees_every_tenant_and_every_role(client, signed_in, seeded, page):
    signed_in(role="admin")
    html = _open(client, page).text
    assert "Alpha Secret Corp" in html and "Bravo Secret Corp" in html and "bravo-grader/**" in html
    assert _offered(html) == list(auth.DASHBOARD_API_KEY_ROLES)
    assert {(OWN, _own_key(role)) for role in ALL_ROLES} <= _revocable(html)
    assert 'data-testid="api-key-platform-managed"' not in html


def test_a_tenant_bound_auditor_reads_the_keys_without_form_or_buttons(client, signed_in, seeded):
    signed_in(role="auditor", tenant_id=OWN)
    html = client.get(PAGE).text
    assert "alpha admin name" in html and [word for word in FOREIGN if word in html] == []
    assert f'action="{FORM}"' not in html and _revocable(html) == set()


@pytest.mark.parametrize("role", ["reviewer", "operator"])
def test_other_tenant_bound_roles_see_no_key(client, signed_in, seeded, role):
    async def created_with_an_environment_key(session):
        session.add(GovernanceEvent(tenant_id=OWN, user_id="key:legacy", event_type="api_key.created", decision="created",
                                    reason="created", details={"key_id": _own_key("viewer"), "actor_key_id": "legacy"}))
        await session.commit()

    _db(seeded, created_with_an_environment_key)
    notices = ('data-testid="env-created-keys-notice"', 'data-testid="unattributed-keys-notice"')
    signed_in(role="tenant_admin", tenant_id=OWN)
    html = client.get(PAGE).text
    assert [notice for notice in notices if notice in html] == list(notices)
    signed_in(role=role, tenant_id=OWN)
    html = client.get(PAGE).text
    assert _creators(html) == {} and "alpha viewer name" not in html
    assert [notice for notice in notices if notice in html] == []
    assert f'action="{FORM}"' not in html


def test_the_own_tenant_is_shown_behind_a_hundred_older_tenants(client, signed_in, session_factory):
    """The tenant list is limited to the first 100 tenants; filtering it afterwards lost the reader's own."""

    async def seed(session):
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        for n in range(101):
            session.add(Tenant(tenant_id=f"t-old-{n:03d}", display_name="old", status="active", created_at=start + timedelta(minutes=n)))
        session.add(Tenant(tenant_id=OWN, display_name="Alpha Secret Corp", status="active", created_at=start + timedelta(days=9)))
        await session.commit()

    _db(session_factory, seed)
    signed_in(role="tenant_admin", tenant_id=OWN)
    html = client.get(PAGE).text
    assert "Alpha Secret Corp" in html and f'<option value="{OWN}" selected>' in html and "t-old-" not in html


# --- issuing ----------------------------------------------------------------------------------------------------------


@both_posts
@pytest.mark.parametrize("role", ALL_ROLES)
def test_a_tenant_admin_issues_exactly_the_delegable_roles(client, signed_in, seeded, path, role):
    who = signed_in(role="tenant_admin", tenant_id=OWN)
    before = _snapshot(seeded)
    response = client.post(path, data={"tenant_id": OWN, "name": "issued", "role": role}, follow_redirects=False)
    if role not in DELEGABLE:
        code = "platform_role_requires_platform_key" if role in PLATFORM_ROLES else "role_not_delegable"
        assert _error(response) == (403, code)
        assert _snapshot(seeded) == before
        return
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    [key] = _new_keys(seeded)
    assert (key.tenant_id, key.name, key.role, key.status, key.revoked) == (OWN, "issued", role, "active", False)
    plaintext = re.search(r"Raw Secret Key:</strong> <code>(rg_[^<]+)</code>", response.text).group(1)
    assert auth.hash_api_key(plaintext) == key.key_hash and response.text.count(plaintext) == 1
    assert plaintext not in client.get(PAGE).text
    [event] = _events(seeded, "api_key.created")
    assert (event.tenant_id, event.user_id, event.decision) == (OWN, f"user:{who.username}", "created")
    assert event.details == {"key_id": key.key_id, "role": role, "key_prefix": plaintext[:8]}


def _issue_platform_key(client, signed_in, session_factory, name: str, approver: str) -> None:
    """v1.6.6 D12: the request writes no key; the approval of a second administrator does."""
    signed_in(role="admin", username="asker")
    assert client.post(FORM, data={"tenant_id": OWN, "name": name, "role": "admin"}).status_code == 202
    assert _new_keys(session_factory) == [] and _events(session_factory, "api_key.created") == []
    [change_id] = _db(session_factory, _change_ids)
    signed_in(role="admin", username=approver)
    done = client.post(f"/dashboard/change-requests/{change_id}/approve", follow_redirects=False)
    assert done.status_code == 303 and "approved%20and%20executed" in done.headers["location"]


async def _change_ids(session) -> list[str]:
    return list((await session.scalars(select(ChangeRequest.change_id).where(ChangeRequest.status == "pending"))).all())


@pytest.mark.parametrize("role", DOMAIN_ROLES + ("admin",))
def test_a_platform_admin_still_issues_the_other_roles(client, signed_in, seeded, role):
    if role == "admin":
        _issue_platform_key(client, signed_in, seeded, "by platform", "approver")
    else:
        signed_in(role="admin")
        assert client.post(FORM, data={"tenant_id": OWN, "name": "by platform", "role": role}).status_code == 200
    assert [(key.tenant_id, key.role) for key in _new_keys(seeded)] == [(OWN, role)]


@both_posts
@pytest.mark.parametrize("role", ["approver", "Admin", "super_admin "])
def test_a_tampered_role_creates_no_key(client, signed_in, seeded, path, role):
    signed_in(role="tenant_admin", tenant_id=OWN)
    before = _snapshot(seeded)
    response = client.post(path, data={"tenant_id": OWN, "name": "bad", "role": role}, follow_redirects=False)
    if role.strip() in PLATFORM_ROLES:
        assert _error(response) == (403, "platform_role_requires_platform_key")
    else:
        assert response.status_code == 303 and response.headers["location"] == f"{PAGE}?tenant_id={OWN}&error=invalid_role"
    assert _snapshot(seeded) == before


@pytest.mark.parametrize(
    ("path", "form_tenant"),
    [
        (FORM, OTHER),
        (FORM, "t-unknown"),
        (_path(OTHER), OTHER),
        (_path(OTHER), ""),
        (_path(OTHER), OWN),
        (_path(OWN), OTHER),
        (_path(OWN), "t-unknown"),
        (_path("t-unknown"), "t-unknown"),
        (_path("t-unknown"), OWN),
    ],
)
@pytest.mark.parametrize("role", ["viewer", "approver"])
def test_a_tenant_admin_cannot_name_another_or_an_unknown_tenant(client, signed_in, seeded, path, form_tenant, role):
    signed_in(role="tenant_admin", tenant_id=OWN)
    before = _snapshot(seeded)
    response = client.post(path, data={"tenant_id": form_tenant, "name": "x", "role": role}, follow_redirects=False)
    assert _error(response) == (403, "tenant_scope_denied")
    assert response.json()["error"]["permission"] == "api_keys.manage"
    assert _snapshot(seeded) == before


@both_posts
def test_a_blank_form_tenant_is_the_own_tenant(client, signed_in, seeded, path):
    signed_in(role="tenant_admin", tenant_id=OWN)
    assert client.post(path, data={"name": "blank", "role": "viewer"}).status_code == 200
    assert [(key.tenant_id, key.name) for key in _new_keys(seeded)] == [(OWN, "blank")]


@pytest.mark.parametrize(("path_tenant", "form_tenant"), [(OWN, OTHER), (OWN, "t-unknown"), ("t-unknown", OWN)])
def test_a_platform_admin_must_name_one_tenant(client, signed_in, seeded, path_tenant, form_tenant):
    signed_in(role="admin")
    before = _snapshot(seeded)
    response = client.post(_path(path_tenant), data={"tenant_id": form_tenant, "name": "x", "role": "viewer"}, follow_redirects=False)
    assert _error(response) == (422, "tenant_path_mismatch")
    assert _snapshot(seeded) == before


def test_only_the_platform_creates_a_missing_tenant(client, signed_in, seeded):
    signed_in(role="tenant_admin", tenant_id="t-ghost")
    before = _snapshot(seeded)
    assert [word for word in FOREIGN if word in client.get(PAGE).text] == []
    for path in (FORM, _path("t-ghost")):
        response = client.post(path, data={"tenant_id": "t-ghost", "name": "x", "role": "viewer"}, follow_redirects=False)
        assert _error(response) == (404, "tenant_not_found")
    assert _snapshot(seeded) == before

    signed_in(role="admin")
    assert client.post(FORM, data={"tenant_id": "t-ghost", "name": "x", "role": "viewer"}).status_code == 200
    assert [key.tenant_id for key in _new_keys(seeded)] == ["t-ghost"]
    assert [row[0] for row in _snapshot(seeded)[0]] == [OWN, OTHER, "t-ghost"]


# --- revoking ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("role", ALL_ROLES)
def test_a_tenant_admin_revokes_exactly_the_delegable_roles(client, signed_in, seeded, role):
    who = signed_in(role="tenant_admin", tenant_id=OWN)
    before = _snapshot(seeded)
    response = client.post(_revoke_path(OWN, _own_key(role)), follow_redirects=False)
    if role not in DELEGABLE:
        assert _error(response) == (403, "key_managed_by_platform")
        assert _snapshot(seeded) == before
        signed_in(role="admin")
        assert client.post(_revoke_path(OWN, _own_key(role)), follow_redirects=False).status_code == 303
        assert _key(seeded, _own_key(role)).revoked is True
        return
    assert response.status_code == 303 and response.headers["location"] == f"{PAGE}?tenant_id={OWN}"
    key = _key(seeded, _own_key(role))
    assert (key.status, key.revoked) == ("revoked", True) and key.revoked_at is not None
    [event] = _events(seeded, "api_key.revoked")
    assert (event.tenant_id, event.user_id) == (OWN, f"user:{who.username}")
    assert event.details == {"key_id": key.key_id, "key_prefix": "rg_abcde"}
    page = client.get(response.headers["location"]).text
    assert [word for word in FOREIGN if word in page] == []
    assert _revocable(page) == {(OWN, _own_key(other)) for other in DELEGABLE if other != role}


def test_a_tenant_admin_cannot_revoke_in_another_tenant(client, signed_in, seeded):
    signed_in(role="tenant_admin", tenant_id=OWN)
    foreign = _key(seeded, _foreign_key("viewer"))
    before = _snapshot(seeded)
    for path in (_revoke_path(OTHER, foreign.key_id), _revoke_path(OTHER, _own_key("viewer")), _revoke_path("t-unknown", foreign.key_id)):
        assert _error(client.post(path, follow_redirects=False)) == (403, "tenant_scope_denied")
    # In the own tenant a foreign key (by key id or row id) looks like one that does not exist.
    for key_id in (foreign.key_id, str(foreign.id), "key_missing"):
        assert _error(client.post(_revoke_path(OWN, key_id), follow_redirects=False)) == (404, "api_key_not_found")
    assert _snapshot(seeded) == before


# --- session rules ----------------------------------------------------------------------------------------------------

WRITES = [
    (FORM, {"tenant_id": OWN, "name": "x", "role": "viewer"}),
    (_path(OWN), {"tenant_id": OWN, "name": "x", "role": "viewer"}),
    (_revoke_path(OWN, _own_key("viewer")), {}),
]
every_write = pytest.mark.parametrize(("path", "data"), WRITES, ids=["form", "path", "revoke"])


@every_write
def test_an_old_session_is_sent_to_re_authentication(client, signed_in, seeded, path, data):
    who = signed_in(role="tenant_admin", tenant_id=OWN)

    async def age(session):
        row = await session.scalar(select(DashboardSession).where(DashboardSession.session_id == who.session_id))
        row.reauth_at = datetime.now(timezone.utc) - timedelta(hours=1)
        await session.commit()

    _db(seeded, age)
    before = _snapshot(seeded)
    headers = {"referer": f"http://testserver{PAGE}", "origin": "http://testserver"}
    response = client.post(path, data=data, headers=headers, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/dashboard/reauth?next=%2Fdashboard%2Fgovernance"
    assert _snapshot(seeded) == before


@every_write
def test_a_form_without_the_csrf_token_is_refused(client, signed_in, seeded, path, data):
    signed_in(role="tenant_admin", tenant_id=OWN)
    signed_in.auto_csrf["on"] = False
    before = _snapshot(seeded)
    assert _error(client.post(path, data=data, follow_redirects=False)) == (403, "csrf_token_invalid")
    assert _snapshot(seeded) == before


def test_the_forms_of_the_page_carry_the_csrf_token(client, signed_in, seeded):
    who = signed_in(role="tenant_admin", tenant_id=OWN)
    html = client.get(PAGE).text
    forms = [part.split("</form>", 1)[0] for part in html.split("<form ")[1:] if "/api-keys" in part.split(">", 1)[0]]
    assert len(forms) == 1 + len(DELEGABLE)
    assert all(f'name="_csrf" value="{who.csrf}"' in form for form in forms)


@pytest.mark.parametrize(("role", "tenant_id"), [("tenant_admin", None), ("admin", OWN)])
def test_an_account_that_breaks_the_tenant_rule_is_refused(client, signed_in, seeded, role, tenant_id):
    """``tenant_rule_problem`` keeps such accounts out; a row changed outside the application must not read every key."""
    who = signed_in(role="tenant_admin", tenant_id=OWN)

    async def tamper(session):
        row = await session.scalar(select(DashboardUser).where(DashboardUser.username == who.username))
        row.role, row.tenant_id = role, tenant_id
        await session.commit()

    _db(seeded, tamper)
    before = _snapshot(seeded)
    page = client.get(PAGE)
    assert page.status_code == 403 and 'data-testid="forbidden-reason">tenant_scope<' in page.text
    for path, data in WRITES:
        assert _error(client.post(path, data=data, follow_redirects=False)) == (403, "tenant_scope_denied")
    assert _snapshot(seeded) == before


# --- who created a key, as a tenant reader sees it --------------------------------------------------------------------

# key name -> (event user_id, details.actor_key_id, what the platform sees, what a reader of OWN sees)
CREATORS: dict[str, tuple[str, str, str, str]] = {
    "by own key": ("key:key_alpha_admin", "key_alpha_admin", "key:key_alpha_admin", "key:key_alpha_admin"),
    "by foreign key": ("key:key_bravo_admin", "key_bravo_admin", "key:key_bravo_admin", "platform"),
    "by unknown key": ("key:key_gone", "key_gone", "key:key_gone", "platform"),
    "by own user": ("user:anna", "", "user:anna", "user:anna"),
    "by foreign user": ("user:bravo-ben", "", "user:bravo-ben", "platform"),
    "by platform user": ("user:root-pat", "", "user:root-pat", "platform"),
    "by sign-in off": ("dashboard-admin", "", "dashboard-admin", "platform"),
    "by environment key": ("key:legacy", "legacy", "environment key (legacy)", "platform"),
    "by cli": ("cli", "", "cli", "cli"),
}


@pytest.fixture
def created_by(seeded, signed_in):
    signed_in(role="tenant_admin", tenant_id=OWN, username="anna")
    signed_in(role="tenant_admin", tenant_id=OTHER, username="bravo-ben")
    signed_in(role="tenant_admin", tenant_id=OWN, username="anna-dot.")
    for username in ("root-pat", "root-pat-", "root-kim@", "root-dot."):
        signed_in(role="admin", username=username)

    async def seed(session):
        for number, (name, (user_id, actor_key_id, _, _)) in enumerate(CREATORS.items()):
            key_id = f"key_made_{number}"
            session.add(TenantApiKey(key_id=key_id, tenant_id=OWN, name=name, key_prefix="rg_abcde", key_hash=auth.hash_api_key(key_id),
                                     role="viewer", status="active", revoked=False))
            details = {"key_id": key_id, **({"actor_key_id": actor_key_id} if actor_key_id else {})}
            session.add(GovernanceEvent(tenant_id=OWN, user_id=user_id, event_type="api_key.created", decision="created",
                                        reason=f"API key {key_id} created.", details=details))
        await session.commit()

    _db(seeded, seed)
    return seeded


@pytest.mark.parametrize(("role", "page"), [("tenant_admin", "get"), ("tenant_admin", "form"), ("tenant_admin", "path"), ("auditor", "get")])
def test_a_tenant_reader_sees_platform_instead_of_a_foreign_creator(client, signed_in, created_by, role, page):
    before = [(e.user_id, e.reason, e.details) for e in _events(created_by, "api_key.created")]
    signed_in(role=role, tenant_id=OWN)
    html = _open(client, page).text
    shown = _creators(html)
    assert {name: shown[name][1] for name in CREATORS} == {name: row[3] for name, row in CREATORS.items()}
    assert {name for name, (kind, _) in shown.items() if kind == "platform"} == {n for n, row in CREATORS.items() if row[3] == "platform"}
    assert shown["alpha viewer name"] == ("unknown", "unknown")  # no event: nobody to hide
    assert "dashboard-admin" not in _key_table(html)
    assert [text for text in (*FOREIGN, "key_gone", "root-pat") if text in html] == []  # the whole page, events included
    # A projection on reading: the stored events stay as they were.
    assert [(e.user_id, e.reason, e.details) for e in _events(created_by, "api_key.created")][: len(before)] == before


def _event_rows(html: str) -> list[tuple[str, str, str]]:
    """``(user, event type, reason)`` of the events table."""
    section = html.split("<h2>Recent Governance Events ", 1)[1].split("</section>", 1)[0]
    rows = [re.findall(r"<td>(.*?)</td>", row) for row in section.split("<tr>")]
    return [(cells[1], cells[2], cells[5]) for cells in rows if len(cells) == 7]


def _all_events(session_factory) -> dict[int, tuple]:
    async def read(session):
        events = (await session.scalars(select(GovernanceEvent))).all()
        return {e.id: (e.tenant_id, e.user_id, e.event_type, e.reason, e.details) for e in events}

    return _db(session_factory, read)


@three_pages
def test_a_key_the_platform_issued_names_nobody_outside_the_tenant(client, signed_in, seeded, page):
    """The keys and events are really written: by a platform key of the other tenant and by a platform account."""
    caller = ApiKeyActor.from_auth(auth.AuthContext(enabled=True, tenant_id=OTHER, role="admin", key_id=_foreign_key("admin"), source="db"))
    issued = _db(seeded, lambda s: issue_api_key(s, actor=caller, tenant_id=OWN, name="made by key", role="viewer"))
    key_id = issued.record.key_id
    signed_in(role="admin", username="root-pat")
    assert client.post(FORM, data={"tenant_id": OWN, "name": "made by user", "role": "viewer"}).status_code == 200
    stored = _all_events(seeded)
    created = {row[1] for row in stored.values() if row[2] == "api_key.created"}
    assert created == {f"key:{_foreign_key('admin')}", "user:root-pat"}

    signed_in(role="tenant_admin", tenant_id=OWN)
    html = _open(client, page).text
    assert [text for text in (*FOREIGN, "root-pat") if text in html] == []
    shown = _creators(html)
    assert shown["made by key"] == shown["made by user"] == ("platform", "platform")
    rows = _event_rows(html)
    assert ("platform", "api_key.created", f"API key {key_id} created.") in rows
    assert ("platform", "api_key.created", f"API key made by user (viewer) issued for tenant {OWN}.") in rows
    after = _all_events(seeded)
    assert {event_id: after[event_id] for event_id in stored} == stored

    signed_in(role="admin")
    rows = _event_rows(client.get(f"{PAGE}?tenant_id={OWN}").text)
    assert (f"key:{_foreign_key('admin')}", "api_key.created", f"API key {key_id} created.") in rows
    assert ("user:root-pat", "api_key.created", f"API key made by user (viewer) issued for tenant {OWN}.") in rows


@pytest.mark.parametrize(
    ("user_id", "reason", "shown_user", "shown_reason"),
    [
        ("user:root-pat", "Updated by user:root-pat", "platform", "Updated by platform"),
        ("user:root-pat", "Asked by root-pat.", "platform", "Asked by root-pat."),  # a bare username is never replaced
        ("user:root-pat", "user:root-pat, (user:root-pat) or user:root-pat.", "platform", "platform, (platform) or platform."),
        ("user:root-pat-", "By user:root-pat-", "platform", "By platform"),
        ("cli", "By user:root-pat- and user:root-kim@", "cli", "By platform and platform"),  # named by the reason only
        ("user:root-pat-", "By user:root-pat-, (user:root-pat-) or user:root-pat-.", "platform", "By platform, (platform) or platform."),
        ("user:root-kim@", "By user:root-kim@", "platform", "By platform"),
        ("user:root-kim@", "By user:root-kim@, (user:root-kim@) or user:root-kim@.", "platform", "By platform, (platform) or platform."),
        ("cli", "By user:root-dot.", "cli", "By platform."),
        ("cli", "By user:anna.", "cli", "By user:anna."),
        ("cli", "By user:anna-dot. and user:anna-dot", "cli", "By user:anna-dot. and platform"),
        ("cli", "By key:key_bravo_viewer, not key_bravo_viewer", "cli", "By platform, not key_bravo_viewer"),  # only text names it
        ("key:key_gone", "key_gone by key:key_gone", "platform", "key_gone by platform"),  # no such key: nobody's id
        ("key:key_bravo_admin", "key_bravo_admin_2 (id=key_bravo_admin).", "platform", "key_bravo_admin_2 (id=platform)."),
        ("key:key_bravo_admin", "Key key_bravo_admin did it", "platform", "Key platform did it"),
        ("key:legacy", "legacy import by key:legacy.", "platform", "legacy import by platform."),
        ("user:anna", "Asked by user:anna, approved by user:root-pat.", "user:anna", "Asked by user:anna, approved by platform."),
        ("key:key_alpha_admin", "By key_alpha_admin", "key:key_alpha_admin", "By key_alpha_admin"),
        ("agent-7", "end user agent-7", "agent-7", "end user agent-7"),
        ("dashboard-admin", "by dashboard-admin", "platform", "by dashboard-admin"),  # D17: an account of the platform
    ],
)
def test_the_events_table_hides_exactly_the_foreign_identities(client, signed_in, created_by, user_id, reason, shown_user, shown_reason):
    async def add(session):
        session.add(GovernanceEvent(tenant_id=OWN, user_id=user_id, event_type="probe", decision="x", reason=reason))
        await session.commit()

    _db(created_by, add)
    stored = _all_events(created_by)
    signed_in(role="tenant_admin", tenant_id=OWN)
    assert [row for row in _event_rows(client.get(PAGE).text) if row[1] == "probe"] == [(shown_user, "probe", shown_reason)]
    signed_in(role="admin")
    assert [row for row in _event_rows(client.get(f"{PAGE}?tenant_id={OWN}").text) if row[1] == "probe"] == [(user_id, "probe", reason)]
    after = _all_events(created_by)
    assert {event_id: after[event_id] for event_id in stored} == stored


def _reasons(client, signed_in) -> list[tuple[str, str, str]]:
    signed_in(role="auditor", tenant_id=OWN)
    return _event_rows(client.get(PAGE).text)


@pytest.mark.parametrize("name", ["admin", "operator"])
def test_a_username_that_is_a_role_does_not_rewrite_the_role(client, signed_in, seeded, name):
    if name == "admin":  # the actor of the event is the approver
        _issue_platform_key(client, signed_in, seeded, "k1", name)
    else:
        signed_in(role="admin", username=name)
        assert client.post(FORM, data={"tenant_id": OWN, "name": "k1", "role": name}).status_code == 200
    assert ("platform", "api_key.created", f"API key k1 ({name}) issued for tenant {OWN}.") in _reasons(client, signed_in)


def test_a_key_name_cannot_rewrite_other_events(client, signed_in, seeded):
    """The names in one event are chosen by the tenant; they must not hide what another event says."""
    own_id, own_name = _own_key("viewer"), "alpha viewer name"
    who = signed_in(role="tenant_admin", tenant_id=OWN)
    crafted = f"user:{own_id} user:revoked user:{own_name} key:{own_id}x"
    assert client.post(FORM, data={"tenant_id": OWN, "name": crafted, "role": "viewer"}).status_code == 200
    assert client.post(_revoke_path(OWN, own_id), follow_redirects=False).status_code == 303
    [stored] = _events(seeded, "api_key.revoked")
    assert stored.reason == f"API key {own_name} (id={own_id}) revoked from Governance Dashboard."
    rows = _reasons(client, signed_in)
    assert (f"user:{who.username}", "api_key.revoked", stored.reason) in rows
    shown = f"API key platform platform platform viewer name platform (viewer) issued for tenant {OWN}."
    assert (f"user:{who.username}", "api_key.created", shown) in rows


def test_an_event_user_cannot_rewrite_other_events(client, signed_in, seeded):
    async def add(session):
        for user_id in ("user:revoked", f"key:{_own_key('viewer')}x", "key:revoked", "user:name"):
            session.add(GovernanceEvent(tenant_id=OWN, user_id=user_id, event_type="probe", decision="x", reason="a run"))
        await session.commit()

    _db(seeded, add)
    signed_in(role="tenant_admin", tenant_id=OWN)
    assert client.post(_revoke_path(OWN, _own_key("viewer")), follow_redirects=False).status_code == 303
    [stored] = _events(seeded, "api_key.revoked")
    assert (stored.user_id, "api_key.revoked", stored.reason) in _reasons(client, signed_in)


def test_a_key_name_does_not_tell_which_platform_usernames_exist(client, signed_in, seeded):
    signed_in(role="admin", username="root-pat")
    assert client.post(FORM, data={"tenant_id": OWN, "name": "k", "role": "viewer"}).status_code == 200
    who = signed_in(role="tenant_admin", tenant_id=OWN)
    for name in ("root-bob root-pat", "user:root-bob user:root-pat"):
        assert client.post(FORM, data={"tenant_id": OWN, "name": name, "role": "viewer"}).status_code == 200
    rows = _reasons(client, signed_in)
    for shown in ("root-bob root-pat", "platform platform"):  # a real and an invented account look the same
        assert (f"user:{who.username}", "api_key.created", f"API key {shown} (viewer) issued for tenant {OWN}.") in rows


def test_the_owners_of_all_actors_are_looked_up_once(client, signed_in, created_by, monkeypatch):
    calls = []

    async def counted(session, labels):
        calls.append(set(labels))
        return await load_actor_tenants(session, labels)

    monkeypatch.setattr(actor_projection, "load_actor_tenants", counted)
    signed_in(role="tenant_admin", tenant_id=OWN)
    assert client.get(PAGE).status_code == 200
    assert len(calls) == 1 and {"key:key_bravo_admin", "user:root-pat"} <= calls[0]


def test_the_platform_still_sees_who_created_each_key(client, signed_in, created_by):
    signed_in(role="admin")
    shown = _creators(client.get(f"{PAGE}?tenant_id={OWN}").text)
    assert {name: shown[name][1] for name in CREATORS} == {name: row[2] for name, row in CREATORS.items()}


@pytest.mark.parametrize(
    ("updated_by", "shown"),
    [
        ("key:key_bravo_admin", "platform"),
        ("user:bravo-ben", "platform"),
        ("user:root-pat", "platform"),
        ("user:anna", "user:anna"),
        ("key:key_alpha_admin", "key:key_alpha_admin"),
        ("release team", "release team"),  # free text of the API caller, not an identity
    ],
)
def test_the_policy_table_hides_a_foreign_editor(client, signed_in, created_by, updated_by, shown):
    async def edit(session):
        policy = await session.scalar(select(TenantEvaluationPolicy).where(TenantEvaluationPolicy.tenant_id == OWN))
        policy.updated_by = updated_by
        await session.commit()

    _db(created_by, edit)

    def editor() -> str:
        section = client.get(PAGE, params={"tenant_id": OWN}).text.split('id="evaluation-policy"', 1)[1]
        row = next(part for part in section.split("<tr>") if f"<td>{OWN}</td>" in part)
        return re.findall(r"<td>([^<]*)</td>", row)[-1]

    signed_in(role="tenant_admin", tenant_id=OWN)
    assert editor() == shown
    signed_in(role="admin")
    assert editor() == updated_by


# --- one service ------------------------------------------------------------------------------------------------------


def test_the_router_changes_keys_only_through_the_key_service():
    tree = ast.parse(Path("app/ui/routers/governance.py").read_text(encoding="utf-8"))
    names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)} | {
        alias.name for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) for alias in node.names}
    assert {"issue_api_key", "revoke_api_key"} <= names
    assert names & {"create_tenant_api_key", "revoke_tenant_api_key", "generate_api_key", "hash_api_key", "TENANT_ADMIN"} == set()
