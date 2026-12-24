"""v1.6.6 P3b.2: asking for and approving a platform API key on the Dashboard (plan D12, D13, D17 pending area).

The form stores a change request and shows the key once; a second administrator approves it on the change-request page.
What a request leaves behind is read from the database in a new session after the answer.
"""

from __future__ import annotations

import asyncio
import html as html_text
import logging
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import unquote

import pytest
from sqlalchemy import select, text, update

from app.core.config import get_settings
from app.models.access import ChangeRequest
from app.models.base import Base
from app.models.governance_event import GovernanceEvent
from app.models.tenant import Tenant, TenantApiKey
from app.services import auth
from app.services import change_requests as crs
from app.ui import security
from app.ui.routers import governance

OWN = "t-alpha"
OTHER = "t-bravo"
PAGE = "/dashboard/governance"
CHANGES = "/dashboard/change-requests"
FORM = f"{PAGE}/api-keys"
PATH = f"{PAGE}/tenants/{OWN}/api-keys"
AREA = 'data-testid="pending-platform-keys"'
ACTION = crs.API_KEY_ISSUE_PLATFORM

both_posts = pytest.mark.parametrize("path", [FORM, PATH], ids=["form", "path"])


@pytest.fixture(autouse=True)
def _fresh_denial_log():
    security.reset_denial_log()
    yield
    security.reset_denial_log()


def _db(session_factory, step):
    async def run():
        async with session_factory() as session:
            return await step(session)

    return asyncio.run(run())


def _all(session_factory, model) -> list:
    async def read(session):
        return list((await session.scalars(select(model).order_by(model.id))).all())

    return _db(session_factory, read)


def _change(session_factory, model, column, value, **values) -> None:
    async def write(session):
        await session.execute(update(model).where(column == value).values(**values))
        await session.commit()

    _db(session_factory, write)


def _dump(session_factory) -> str:
    async def read(session):
        parts = []
        for table in Base.metadata.sorted_tables:
            parts += [str(tuple(row)) for row in await session.execute(select(table))]
        return "\n".join(parts)

    return _db(session_factory, read)


@pytest.fixture
def db(session_factory):
    async def seed(session):
        session.add_all(Tenant(tenant_id=name, display_name=name, status="active") for name in (OWN, OTHER))
        await session.commit()

    _db(session_factory, seed)
    return session_factory


def _tenants(db) -> list[str]:
    return [tenant.tenant_id for tenant in _all(db, Tenant)]


def _nothing_stored(db) -> bool:
    """No key, no request, no tenant and no event but refusals and accounts."""
    events = {event.event_type for event in _all(db, GovernanceEvent)}
    return (_all(db, TenantApiKey), _all(db, ChangeRequest), _tenants(db)) == ([], [], [OWN, OTHER]) and not any(
        name.startswith(("api_key.", "change_request.", "tenant.")) for name in events)


def _post(client, path: str = FORM, **data):
    return client.post(path, data={"tenant_id": OWN, "name": "deploy", "role": "admin", **data}, follow_redirects=False)


def _plaintext(html: str) -> str:
    return re.search(r"Raw Secret Key:</strong> <code>(rg_[^<]+)</code>", html).group(1)


def _asked(client, db, path: str = FORM, **data) -> tuple[str, ChangeRequest]:
    """Ask for a platform key; the plaintext and the newest stored request."""
    response = _post(client, path, **data)
    assert response.status_code == 202, response.text[:300]
    return _plaintext(response.text), _all(db, ChangeRequest)[-1]


def _part(html: str, test_id: str) -> str:
    """The text of the element with this test ID (elements without a nested element of the same tag)."""
    tag, content = re.search(rf'<(\w+)[^>]*data-testid="{test_id}"[^>]*>(.*)', html, re.S).groups()
    return html_text.unescape(" ".join(re.sub(r"<[^>]+>", " ", content.split(f"</{tag}>", 1)[0]).split()))


def _pending_rows(html: str) -> dict[str, list[str]]:
    """``{chg_ id: cells}`` of the pending area."""
    area = html.split(AREA, 1)[1].split("</section>", 1)[0]
    rows = re.findall(r'<tr data-testid="pending-platform-key-row" data-change-id="([^"]+)">(.*?)</tr>', area, re.S)
    return {change_id: [" ".join(re.sub(r"<[^>]+>", "", cell).split()) for cell in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)]
            for change_id, row in rows}


def _request_row(client, change_id: str) -> str:
    page = client.get(CHANGES).text
    return page.split(f'data-testid="change-request-row" data-change-id="{change_id}"', 1)[1].split("</tr>", 1)[0]


def _key_table(html: str) -> str:
    return html.split("<h2>API Keys ", 1)[1].split("</section>", 1)[0]


# --- asking ------------------------------------------------------------------------------------------------------------


@both_posts
@pytest.mark.parametrize("configured", ["", "retention.apply"])
def test_a_platform_key_is_requested_not_issued(client, signed_in, db, monkeypatch, path, configured):
    monkeypatch.setenv("DUAL_CONTROL_ACTIONS", configured)
    alice = signed_in(role="admin", username="alice")
    response = _post(client, path)
    assert response.status_code == 202 and response.headers["cache-control"] == "no-store"
    page = response.text
    plaintext = _plaintext(page)
    assert page.count(plaintext) == 1

    [stored] = _all(db, ChangeRequest)
    assert (stored.action, stored.status, stored.tenant_id) == (ACTION, "pending", None)
    assert (stored.requested_by, stored.result["requester"]["user_id"]) == ("user:alice", alice.user_id)
    payload = stored.payload
    assert payload["key_hash"] == auth.hash_api_key(plaintext) and payload["key_prefix"] == plaintext[:8]
    assert (payload["name"], payload["role"], payload["tenant_id"]) == ("deploy", "admin", OWN)
    assert payload["issued_by"] == f"dashboard:{alice.user_id}"
    assert _all(db, TenantApiKey) == []
    assert [e.event_type for e in _all(db, GovernanceEvent) if e.event_type.startswith(("api_key.", "change_request."))] == [
        "change_request.created"]

    shown = _part(page, "requested-key")
    assert "Not active until approved | 核准後才生效" in shown
    assert stored.change_id in shown and payload["expires_at"] in shown and "One-Time API Key Issued" not in page
    assert "deploy" not in _key_table(page)
    [cells] = _pending_rows(page).values()
    assert cells[:6] == [stored.change_id, f"{plaintext[:8]}...", "deploy", "admin", OWN, "pending"]
    assert payload["expires_at"] in cells and "user:alice" in cells

    monkeypatch.setenv("AUTH_ENABLED", "true")
    get_settings.cache_clear()
    waiting = client.get("/v1/runs", headers={"X-API-Key": plaintext})
    assert (waiting.status_code, waiting.json()["error"]["code"]) == (401, "invalid_api_key")


def test_a_platform_role_never_reaches_the_direct_issue(client, signed_in, db, monkeypatch):
    async def direct(*args, **kwargs):
        raise AssertionError("issued without a second person")

    monkeypatch.setattr(governance, "issue_api_key", direct)
    for sign_in in ({"role": "admin"}, {"role": "tenant_admin", "tenant_id": OWN}):
        signed_in(**sign_in)
        assert _post(client).status_code == (202 if sign_in["role"] == "admin" else 403)


@pytest.mark.parametrize("role", [role for role in auth.DASHBOARD_API_KEY_ROLES if role != "admin"])
def test_other_roles_are_issued_at_once(client, signed_in, db, role):
    signed_in(role="admin")
    response = _post(client, role=role)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert "One-Time API Key Issued" in response.text and 'data-testid="requested-key"' not in response.text
    assert [(key.role, key.key_hash) for key in _all(db, TenantApiKey)] == [(role, auth.hash_api_key(_plaintext(response.text)))]
    assert _all(db, ChangeRequest) == []


@pytest.mark.parametrize("role", ["admin", "super_admin"])
@both_posts
def test_a_tenant_admin_cannot_ask(client, signed_in, db, path, role):
    signed_in(role="tenant_admin", tenant_id=OWN)
    response = _post(client, path, role=role)
    assert (response.status_code, response.json()["error"]["code"]) == (403, "platform_role_requires_platform_key")
    assert _nothing_stored(db)


def test_without_sign_in_the_page_says_that_nobody_can_approve(client, db):
    response = _post(client)
    assert response.status_code == 202
    [stored] = _all(db, ChangeRequest)
    assert (stored.requested_by, stored.payload["issued_by"]) == ("dashboard-admin", "dashboard:local-admin")
    assert "python -m app.jobs.api_keys create" in _part(response.text, "pending-platform-keys-sign-in-off")
    assert _all(db, TenantApiKey) == []


def test_with_sign_in_the_page_has_no_such_notice(client, signed_in, db):
    signed_in(role="admin")
    assert "pending-platform-keys-sign-in-off" not in client.get(PAGE).text


# --- the plaintext and the hash ----------------------------------------------------------------------------------------


def test_the_plaintext_is_in_one_answer_only(client, signed_in, db, caplog):
    caplog.set_level(logging.DEBUG)
    signed_in(role="admin", username="alice")
    plaintext, stored = _asked(client, db)
    key_hash = stored.payload["key_hash"]
    answers = [client.get(PAGE), client.get(f"{PAGE}?tenant_id={OWN}"), client.get(CHANGES), client.get("/v1/change-requests"),
               client.get("/v1/governance/events")]
    signed_in(role="admin", username="bob")
    approved = client.post(f"{CHANGES}/{stored.change_id}/approve", follow_redirects=False)
    assert approved.status_code == 303 and "approved and executed" in unquote(approved.headers["location"])
    answers += [approved, client.get(approved.headers["location"]), client.get(f"{PAGE}?tenant_id={OWN}"),
                client.get("/v1/change-requests"), client.get("/v1/governance/events")]
    for answer in answers:
        for secret in (plaintext, key_hash):
            assert secret not in answer.text and secret not in str(answer.headers) and secret not in str(answer.request.url)
    assert plaintext not in caplog.text
    # At DEBUG the SQLite driver of the tests traces each statement with its values; everything else must not name the hash.
    assert [record.name for record in caplog.records if key_hash in record.getMessage() and record.name != "aiosqlite"] == []
    everything = _dump(db)
    assert plaintext not in everything and everything.count(key_hash) == 2  # the request and the key itself


# --- from the request to the key ---------------------------------------------------------------------------------------


def test_the_approved_key_is_the_requested_one(client, signed_in, db, monkeypatch):
    alice = signed_in(role="admin", username="alice")
    plaintext, stored = _asked(client, db)
    own = client.post(f"{CHANGES}/{stored.change_id}/approve", follow_redirects=False)
    assert (own.status_code, own.json()["error"]["code"]) == (403, "change_request_self_approval_forbidden")
    signed_in(role="admin", username="bob")
    row = _request_row(client, stored.change_id)
    fields = {name: _part(row, f"platform-key-{name}") for name in ("prefix", "name", "role", "tenant", "expires", "issuer")}
    assert fields == {"prefix": f"{plaintext[:8]}...", "name": "deploy", "role": "admin", "tenant": OWN,
                      "expires": stored.payload["expires_at"], "issuer": f"dashboard:{alice.user_id}"}
    assert client.post(f"{CHANGES}/{stored.change_id}/approve", follow_redirects=False).status_code == 303

    [key] = _all(db, TenantApiKey)
    assert (key.key_id, key.key_hash, key.role, key.tenant_id) == (
        stored.payload["key_id"], auth.hash_api_key(plaintext), "admin", OWN)
    assert key.expires_at.replace(tzinfo=timezone.utc) == datetime.fromisoformat(stored.payload["expires_at"])
    assert key.issued_by_key_id == f"dashboard:{alice.user_id}"
    page = client.get(f"{PAGE}?tenant_id={OWN}").text
    assert _pending_rows(page) == {} and "deploy" in _key_table(page) and "user:alice" in _key_table(page)
    monkeypatch.setenv("AUTH_ENABLED", "true")
    get_settings.cache_clear()
    assert client.get("/v1/tenants", headers={"X-API-Key": plaintext}).status_code == 200


@pytest.mark.parametrize("end", ["reject", "cancel"])
def test_a_request_that_ends_without_approval_leaves_no_key(client, signed_in, db, end):
    signed_in(role="admin", username="alice")
    _, stored = _asked(client, db)
    if end == "reject":
        signed_in(role="admin", username="bob")
    assert client.post(f"{CHANGES}/{stored.change_id}/{end}", follow_redirects=False).status_code == 303
    assert _all(db, ChangeRequest)[0].status == f"{end}ed".replace("canceled", "cancelled")
    assert _all(db, TenantApiKey) == [] and _tenants(db) == [OWN, OTHER]
    assert _pending_rows(client.get(PAGE).text) == {}


# --- who sees it (D12, D17) --------------------------------------------------------------------------------------------


def test_a_platform_reader_sees_the_requests_of_every_tenant(client, signed_in, db):
    signed_in(role="admin", username="alice")
    _, first = _asked(client, db)
    _, second = _asked(client, db, tenant_id=OTHER, name="other")
    for role in ("admin", "auditor"):
        signed_in(role=role)
        for url in (PAGE, f"{PAGE}?tenant_id={OWN}"):
            rows = _pending_rows(client.get(url).text)
            assert {change_id: cells[4] for change_id, cells in rows.items()} == {first.change_id: OWN, second.change_id: OTHER}


def test_a_platform_account_without_key_access_does_not_see_the_area(client, signed_in, db):
    signed_in(role="admin", username="alice")
    _asked(client, db)
    signed_in(role="operator")
    page = client.get(PAGE)
    assert page.status_code == 200 and AREA not in page.text


@pytest.mark.parametrize("role", ["tenant_admin", "auditor", "reviewer", "operator"])
def test_a_tenant_bound_account_sees_neither_the_area_nor_the_request(client, signed_in, db, role):
    signed_in(role="admin", username="root-alice")
    plaintext, stored = _asked(client, db)
    signed_in(role=role, tenant_id=OWN)
    for url in (PAGE, CHANGES):
        page = client.get(url).text
        assert [word for word in (AREA, stored.change_id, plaintext[:8], "root-alice", stored.payload["key_id"]) if word in page] == []
    for decision in ("approve", "reject", "cancel"):
        assert client.post(f"{CHANGES}/{stored.change_id}/{decision}", follow_redirects=False).status_code == 403
    assert _all(db, ChangeRequest)[0].status == "pending" and _all(db, TenantApiKey) == []


def test_the_key_page_of_a_tenant_admin_has_no_area_after_issuing(client, signed_in, db):
    signed_in(role="admin", username="root-alice")
    _, stored = _asked(client, db)
    signed_in(role="tenant_admin", tenant_id=OWN)
    page = _post(client, role="viewer")
    assert page.status_code == 200 and AREA not in page.text and stored.change_id not in page.text


# --- refusals ----------------------------------------------------------------------------------------------------------


def _refused(client, response, code: str) -> str:
    """A refusal goes back to the page, which explains it in both languages; the text shown."""
    assert response.status_code == 303 and response.headers["location"].endswith(f"&error={code}")
    page = client.get(response.headers["location"])
    assert page.status_code == 200
    shown = _part(page.text, "api-key-error")
    assert shown.startswith(f"{code}: ") and " | " in shown and re.search(r"[\u4e00-\u9fff]", shown)
    return shown


def test_a_platform_key_needs_a_tenant_that_exists(client, signed_in, db):
    signed_in(role="admin")
    _refused(client, _post(client, tenant_id="t-ghost"), "tenant_not_found")
    _refused(client, _post(client, f"{PAGE}/tenants/t-ghost/api-keys", tenant_id="t-ghost"), "tenant_not_found")
    assert _nothing_stored(db)


def test_a_platform_key_needs_an_active_tenant(client, signed_in, db):
    _change(db, Tenant, Tenant.tenant_id, OWN, status="suspended")
    signed_in(role="admin")
    _refused(client, _post(client), "tenant_inactive")
    assert _nothing_stored(db)


def test_the_sixth_open_request_is_refused(client, signed_in, db):
    signed_in(role="admin")
    for _ in range(crs.MAX_PENDING_KEY_REQUESTS):
        _asked(client, db)
    shown = _refused(client, _post(client), "too_many_pending_key_requests")
    assert str(crs.MAX_PENDING_KEY_REQUESTS) in shown
    assert len(_all(db, ChangeRequest)) == crs.MAX_PENDING_KEY_REQUESTS and _all(db, TenantApiKey) == []


@both_posts
@pytest.mark.parametrize("role", ["viewer", "admin"])
@pytest.mark.parametrize("account", [{"role": "admin"}, {"role": "tenant_admin", "tenant_id": OWN}], ids=["platform", "tenant"])
def test_a_name_longer_than_the_column_is_refused(client, signed_in, db, path, role, account):
    signed_in(**account)
    _refused(client, _post(client, path, name="n" * 129, role=role), "key_name_too_long")
    assert _nothing_stored(db)


def test_a_long_name_does_not_create_the_tenant(client, signed_in, db):
    signed_in(role="admin")
    _refused(client, _post(client, tenant_id="t-ghost", name="n" * 129, role="viewer"), "key_name_too_long")
    assert _nothing_stored(db)


@pytest.mark.parametrize("role", ["viewer", "admin"])
def test_the_longest_name_is_kept(client, signed_in, db, role):
    signed_in(role="admin")
    name = "金" * 128
    assert _post(client, name=f"  {name} ", role=role).status_code == (202 if role == "admin" else 200)
    stored = _all(db, ChangeRequest)[0].payload["name"] if role == "admin" else _all(db, TenantApiKey)[0].name
    assert stored == name


def test_the_form_states_the_limit_and_the_approval(client, signed_in, db):
    signed_in(role="admin")
    page = client.get(PAGE).text
    form = page.split(f'action="{FORM}"', 1)[1].split("</form>", 1)[0]
    assert re.search(r'<input name="name"[^>]*maxlength="128"', form)
    assert "second" in _part(page, "api-key-approval-note")
    signed_in(role="tenant_admin", tenant_id=OWN)  # is not offered a platform role
    assert "api-key-approval-note" not in client.get(PAGE).text


def test_only_known_errors_are_shown(client, signed_in, db):
    signed_in(role="admin")
    page = client.get(f"{PAGE}?error=<b>x</b>").text
    assert 'data-testid="api-key-error"' not in page and "<b>x</b>" not in page


# --- a tenant that does not exist yet ----------------------------------------------------------------------------------


def test_a_missing_tenant_is_created_with_the_key(client, signed_in, db):
    signed_in(role="admin")
    assert _post(client, tenant_id="t-ghost", role="viewer").status_code == 200
    created = _all(db, Tenant)[-1]
    settings = get_settings()
    assert (created.tenant_id, created.display_name, created.status) == ("t-ghost", "t-ghost", "active")
    assert (created.request_limit_per_minute, created.high_risk_limit_per_hour) == (
        settings.tenant_request_limit_per_minute, settings.tenant_high_risk_limit_per_hour)
    assert [key.tenant_id for key in _all(db, TenantApiKey)] == ["t-ghost"]


@pytest.mark.parametrize("table", ["tenant_api_keys", "governance_events"])
def test_a_key_that_cannot_be_stored_leaves_no_tenant(client, signed_in, db, table):
    signed_in(role="admin")

    async def refuse_inserts(session):
        await session.execute(text(f"CREATE TRIGGER refuse BEFORE INSERT ON {table} BEGIN SELECT RAISE(ABORT, 'refused'); END"))
        await session.commit()

    _db(db, refuse_inserts)
    with pytest.raises(Exception, match="refused"):
        _post(client, tenant_id="t-ghost", role="viewer")
    assert _nothing_stored(db)


def test_a_refused_key_leaves_no_tenant(client, signed_in, db, monkeypatch):
    async def refuse(*args, **kwargs):
        raise governance.ApiKeyAdminError("role_not_delegable", 403, "refused by the service")

    monkeypatch.setattr(governance, "issue_api_key", refuse)
    signed_in(role="admin")
    response = _post(client, tenant_id="t-ghost", role="viewer")
    assert (response.status_code, response.json()["error"]["code"]) == (403, "role_not_delegable")
    assert _nothing_stored(db)


# --- the change-request page -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("configured", ["", "retention.apply", f"{ACTION},retention.apply"])
def test_the_settings_show_the_action_as_always_on(client, signed_in, db, monkeypatch, configured):
    monkeypatch.setenv("DUAL_CONTROL_ACTIONS", configured)
    signed_in(role="admin")
    page = client.get(CHANGES).text
    cell = page.split('data-testid="change-request-enabled"', 1)[1].split("</td>", 1)[0]
    flags = dict(flag.split(" · ", 1) for flag in re.findall(r'<span class="flag">([^<]*)</span>', cell))
    expected = {action: "off" for action in crs.ACTIONS} | {ACTION: "always on | 固定開啟"}
    if configured:
        expected["retention.apply"] = "on"
    assert flags == expected


def test_the_page_shows_the_listed_fields_and_no_raw_payload(client, signed_in, db):
    signed_in(role="admin")
    _, stored = _asked(client, db)
    signed_in(role="admin", username="bob")
    for status in ("pending", "executed"):
        row = _request_row(client, stored.change_id)
        assert _part(row, "change-request-status") == status
        assert "<pre>" not in row and "key_hash" not in row and stored.payload["key_id"] in row
        client.post(f"{CHANGES}/{stored.change_id}/approve", follow_redirects=False)


def test_the_other_actions_keep_their_payload(client, signed_in, db):
    async def add(session):
        now = datetime.now(timezone.utc)
        session.add(ChangeRequest(
            change_id="chg_other", action=crs.POLICY_PROTECTED_PATHS, target_ref=f"tenant:{OWN}", tenant_id=OWN,
            payload={"protected_paths": ["grader/**"]}, payload_digest="d" * 64, status="pending", requested_by="user:x",
            requested_reason="", requested_at=now, expires_at=now + timedelta(hours=1), result={}, error_code=""))
        await session.commit()

    _db(db, add)
    signed_in(role="admin")
    row = _request_row(client, "chg_other")
    assert "<pre>" in row and "grader/**" in row and "platform-key-role" not in row


def _note(client, change_id: str) -> str:
    shown = _part(_request_row(client, change_id), "change-request-note")
    assert re.search(r"[\u4e00-\u9fff]", shown) and " | " in shown
    return shown


def test_an_expired_request_is_explained_and_leaves_the_area(client, signed_in, db):
    signed_in(role="admin", username="alice")
    _, stored = _asked(client, db)
    _change(db, ChangeRequest, ChangeRequest.change_id, stored.change_id, expires_at=datetime.now(timezone.utc) - timedelta(seconds=1))
    assert _pending_rows(client.get(PAGE).text) == {}
    signed_in(role="admin", username="bob")
    response = client.post(f"{CHANGES}/{stored.change_id}/approve", follow_redirects=False)
    message = _part(client.get(response.headers["location"]).text, "change-request-error")
    assert "change_request_expired" in message and "逾期" in message
    assert "expired" in _note(client, stored.change_id).lower()
    assert _all(db, ChangeRequest)[0].status == "expired" and _all(db, TenantApiKey) == []


def test_a_stale_request_is_explained(client, signed_in, db):
    signed_in(role="admin", username="alice")
    _, stored = _asked(client, db)
    _change(db, Tenant, Tenant.tenant_id, OWN, status="suspended")
    signed_in(role="admin", username="bob")
    response = client.post(f"{CHANGES}/{stored.change_id}/approve", follow_redirects=False)
    assert response.status_code == 303
    message = _part(client.get(response.headers["location"]).text, "change-request-error")
    assert "change_request_stale" in message and "重新申請" in message
    assert "The tenant of the requested key is no longer active." in _note(client, stored.change_id)
    [row] = _all(db, ChangeRequest)
    assert (row.status, row.error_code) == ("failed", "change_request_stale") and _all(db, TenantApiKey) == []


def test_an_interrupted_request_is_explained(client, signed_in, db):
    signed_in(role="admin", username="alice")
    _, stored = _asked(client, db)
    started = datetime.now(timezone.utc)
    _change(db, ChangeRequest, ChangeRequest.change_id, stored.change_id, status="approved", decided_by="user:bob", decided_at=started)
    waiting = _note(client, stored.change_id)
    assert "not known yet" in waiting and "nothing was changed" not in waiting.lower()
    _change(db, ChangeRequest, ChangeRequest.change_id, stored.change_id, decided_at=started - timedelta(minutes=11))
    assert "interrupted" in _note(client, stored.change_id)
    [row] = _all(db, ChangeRequest)
    assert (row.status, row.error_code) == ("failed", "change_request_interrupted") and _all(db, TenantApiKey) == []


def test_an_unknown_result_is_never_called_unchanged(client, signed_in, db, monkeypatch):
    signed_in(role="admin", username="alice")
    _, stored = _asked(client, db)

    async def unknown(*args, **kwargs):
        raise crs.ChangeRequestError(crs.OUTCOME_UNKNOWN, "The result could not be recorded; reload the list later.", 503)

    monkeypatch.setattr(crs, "approve", unknown)
    signed_in(role="admin", username="bob")
    response = client.post(f"{CHANGES}/{stored.change_id}/approve", follow_redirects=False)
    assert response.status_code == 303
    message = _part(client.get(response.headers["location"]).text, "change-request-error")
    assert message.startswith("change_request_outcome_unknown: The result could not be recorded; reload the list later. | ")
    assert re.search(r"[\u4e00-\u9fff]", message)
    assert [claim for claim in ("not changed", "nothing was", "未變更", "沒有變更") if claim in message] == []


def test_the_text_of_an_unexpected_error_of_an_old_row_is_not_shown(client, signed_in, db):
    """Up to v1.6.5 ``error.message`` could hold the text of a database error."""
    signed_in(role="admin", username="alice")
    _, stored = _asked(client, db)
    result = {"requester": {}, "error": {"code": crs.EXECUTION_ERROR, "message": "INSERT INTO secret_values"}}
    _change(db, ChangeRequest, ChangeRequest.change_id, stored.change_id, status="failed", error_code=crs.EXECUTION_ERROR, result=result)
    assert "secret_values" not in client.get(CHANGES).text
    assert "server log" in _note(client, stored.change_id)


# --- after the commit --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("role", ["admin", "operator"])
def test_a_page_that_fails_after_the_commit_still_shows_the_key(client, signed_in, db, monkeypatch, caplog, role):
    async def broken(*args, **kwargs):
        raise RuntimeError("one of the many queries of the page")

    signed_in(role="admin")
    monkeypatch.setattr(governance, "list_governance_events", broken)
    with caplog.at_level("ERROR"):
        response = _post(client, role=role)
    assert response.status_code == (202 if role == "admin" else 200) and response.headers["cache-control"] == "no-store"
    plaintext = _plaintext(response.text)
    assert response.text.count(plaintext) == 1 and "could not be loaded" in _part(response.text, "governance-page-failed")
    if role == "admin":
        [stored] = _all(db, ChangeRequest)
        assert stored.payload["key_hash"] == auth.hash_api_key(plaintext) and stored.change_id in _part(response.text, "requested-key")
    else:
        assert [key.key_hash for key in _all(db, TenantApiKey)] == [auth.hash_api_key(plaintext)]
    assert "one of the many queries" in caplog.text and plaintext not in caplog.text


def test_a_cancelled_request_is_not_answered_with_the_small_page(monkeypatch):
    async def cancelled(*args, **kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(governance, "_governance_page", cancelled)
    monkeypatch.setattr(governance.templates, "TemplateResponse", lambda *args, **kwargs: pytest.fail("rendered for a client that is gone"))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(governance._show_new_key(None, None, tenant_id=OWN, plaintext="rg_x", name="deploy"))


# --- the page and the rules of the decision ----------------------------------------------------------------------------


def test_nobody_is_offered_a_decision_about_their_own_key(client, signed_in, db):
    alice = signed_in(role="admin", username="alice")
    key = TenantApiKey(key_id="key_alice", tenant_id=OWN, name="ci", key_prefix="rg_abcde", key_hash="0" * 64, role="admin", status="active",
                       revoked=False, issued_by_key_id=f"dashboard:{alice.user_id}")

    async def ask(session):
        session.add(key)
        await session.commit()
        context = auth.AuthContext(enabled=True, tenant_id=OWN, role="admin", key_id="key_alice", source="db")
        params = {"actor": governance.ApiKeyActor.from_auth(context), "tenant_id": OWN, "name": "deploy", "role": "admin"}
        requester = crs.Requester.from_api(actor="key:key_alice", role="admin", tenant_id=OWN)
        return (await crs.execute_or_request(session, get_settings(), ACTION, params, requester)).change_request.change_id

    change_id = _db(db, ask)
    row = _request_row(client, change_id)
    assert "Made with an API key that you issued" in row and "change-request-approve" not in row and "change-request-reject" not in row
    signed_in(role="admin", username="bob")
    row = _request_row(client, change_id)
    assert "that you issued" not in row and "change-request-approve" in row and "change-request-reject" in row


def test_a_key_name_is_text_on_every_page(client, signed_in, db):
    name = "<script>alert(1)</script><img src=x onerror=alert(2)>"
    signed_in(role="admin", username="alice")
    response = _post(client, name=name)
    pages = [response.text, client.get(PAGE).text, client.get(CHANGES).text]
    signed_in(role="admin", username="bob")
    change_id = _all(db, ChangeRequest)[0].change_id
    assert client.post(f"{CHANGES}/{change_id}/approve", follow_redirects=False).status_code == 303
    pages += [client.get(CHANGES).text, client.get(f"{PAGE}?tenant_id={OWN}").text]
    for page in pages:
        assert "&lt;script&gt;alert(1)" in page and "<script>alert(1)" not in page and "<img src=x" not in page
