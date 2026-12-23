"""v1.6.6 P3b: requesting and approving platform keys at the same time, on a real Postgres (plan D13, D14).

``tests/test_v166_platform_key_approval.py`` checks the service on SQLite. Here every request goes through the app: the
API asks and revokes, two signed-in administrators approve on the Dashboard. No product function is replaced and no
order depends on time. Three things fix it:

- ``Api.hold``: a test connection holds an advisory lock, so a request stops at a known place: at the lock of the
  requester or of the issuer, at ``CHAIN`` (the audit chain lock: everything is written, ``COMMIT`` is not sent yet) or
  at ``GATE`` (a deferred trigger on the key table: the server is executing ``COMMIT``).
- ``Api.start`` and ``Api.moved`` return when a request waits for a lock, and say for which one (``pg_locks``).
- ``Proxy``: the app reaches the database through it, and it can lose the connection of the next ``COMMIT``.

Tests compare the outcome first and what was waited for last. Every wait has a limit, also on the server."""

from __future__ import annotations

import asyncio
import hashlib
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.deps import get_state_store
from app.core.config import get_settings
from app.infra.postgres import get_session
from app.main import app
from app.models.access import ChangeRequest, DashboardSession, DashboardUser
from app.models.agent_run import AgentRun
from app.models.approval_event import ApprovalEvent
from app.models.audit_chain import AuditChainEntry
from app.models.base import Base
from app.models.evaluation_review import EvaluationReview
from app.models.governance_event import GovernanceEvent
from app.models.retention import RetentionTombstone
from app.models.tenant import Tenant, TenantApiKey
from app.services import audit_chain, auth
from app.services import change_requests as crs
from app.services.access import csrf, sessions
from tests import postgres_helpers as pg

pytestmark = pytest.mark.postgres

WAIT = 15  # one wait
LIMIT = 45  # one scenario
SERVER_LIMITS = {"lock_timeout": "20s", "statement_timeout": "30s", "idle_in_transaction_session_timeout": "40s"}
APP = "rh-app-under-test"  # application_name of the connections of the app

HOME = "t-home"  # where the requesting keys live
TARGET = "t-target"  # where the requested keys will live
PLATFORM = "key_platform"  # the administrator who revokes; nobody issued it and nobody revokes it
APPROVERS = ("bob", "carol")

# Every table these requests reach (the last ones: the audit chain counts older rows once).
TABLES = (Tenant, TenantApiKey, ChangeRequest, DashboardUser, DashboardSession, GovernanceEvent, AuditChainEntry,
          AgentRun, ApprovalEvent, EvaluationReview, RetentionTombstone)

# What a request waits for: the key of an advisory lock, or one of these.
ROW, NOTHING = "row", "nothing"
CHAIN = audit_chain.LOCK_KEY
GATE = 1_660_007
WAITING = text(
    """
    SELECT a.pid, l.locktype, (l.classid::bigint << 32) | l.objid::bigint AS lock
    FROM pg_stat_activity a JOIN pg_locks l ON l.pid = a.pid AND NOT l.granted
    WHERE a.datname = current_database()
    """
)


def _lock(name: str) -> int:
    return int.from_bytes(hashlib.sha256(name.encode()).digest()[:8], "big", signed=True)


def _issuer(key_id: str) -> int:
    return _lock(f"api_key_issuer:{key_id}")


def _requester(key_id: str) -> int:
    return _lock(f"change_request:{crs.API_KEY_ISSUE_PLATFORM}:requester:key:{key_id}")


@pytest.fixture(scope="module")
def pg_dsn():
    """The tables come from the models: the migration has its own tests (``test_v166_key_expiry.py``)."""
    with pg.scratch_database("rh_v166_platform_key") as dsn:
        async def seed(api):
            async with api.engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all, tables=[model.__table__ for model in TABLES])
            await api.add(*(Tenant(tenant_id=name, display_name=name, status="active") for name in (HOME, TARGET)))
            await api.add(_key(PLATFORM), *(
                DashboardUser(user_id=f"usr_{name}", username=name, role="admin", status="active", must_change_password=False)
                for name in APPROVERS))
            async with api.engine.begin() as connection:
                await connection.execute(text(
                    "CREATE FUNCTION gate() RETURNS trigger LANGUAGE plpgsql AS "
                    f"$$BEGIN PERFORM pg_advisory_xact_lock_shared({GATE}); RETURN NULL; END$$"
                ))
                await connection.execute(text(
                    "CREATE CONSTRAINT TRIGGER gate AFTER INSERT ON tenant_api_keys DEFERRABLE INITIALLY DEFERRED "
                    "FOR EACH ROW EXECUTE FUNCTION gate()"
                ))

        _run(dsn, seed)
        yield dsn


@pytest.fixture(autouse=True)
def _authentication_on(monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("API_KEYS", "")
    monkeypatch.setenv("DASHBOARD_AUTH_MODE", "session")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _key(key_id: str, issued_by: str | None = None) -> TenantApiKey:
    """An active platform key; its plaintext is its ``key_id``."""
    return TenantApiKey(
        key_id=key_id, tenant_id=HOME, name=key_id, key_prefix=key_id[:8], role="admin", status="active",
        key_hash=auth.hash_api_key(key_id), revoked=False, issued_by_key_id=issued_by,
    )


class Proxy:
    """Between the app and the database. ``lose``: what happens to the connection of the next ``COMMIT``.

    ``before``: the server never gets it. ``after``: the server has answered, the app does not get the answer.
    ``during``: the app loses the connection at once, the server still executes the ``COMMIT``."""

    def __init__(self, dsn: str) -> None:
        self.url, self.lose, self.down = make_url(dsn), "", False
        self.server, self.tasks = None, set()

    async def open(self) -> str:
        self.server = await asyncio.start_server(self._connection, "127.0.0.1", 0)
        port = self.server.sockets[0].getsockname()[1]
        return self.url.set(host="127.0.0.1", port=port).render_as_string(hide_password=False)

    async def close(self) -> None:
        self.server.close()
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    async def _connection(self, reader, writer) -> None:
        self.tasks.add(asyncio.current_task())
        if self.down:
            return writer.close()
        up_reader, up_writer = await asyncio.open_connection(self.url.host, self.url.port or 5432)
        lost = asyncio.Event()

        async def answers() -> None:
            while data := await up_reader.read(65536):
                if lost.is_set():  # the answer to the lost COMMIT
                    break
                writer.write(data)
            writer.close()

        async def questions() -> None:
            while data := await reader.read(65536):
                if self.lose and b"COMMIT;" in data:
                    when, self.lose = self.lose, ""
                    if when == "before":
                        break
                    lost.set()
                    up_writer.write(data)
                    if when == "during":
                        writer.close()
                    return  # ``answers`` ends the connection
                up_writer.write(data)
            up_writer.close()

        try:
            await asyncio.gather(answers(), questions(), return_exceptions=True)
        finally:
            writer.close()
            up_writer.close()


@dataclass(frozen=True)
class Request:
    """A change request, as the ``202`` answer describes it."""

    change_id: str
    key_id: str
    plaintext: str = field(repr=False)
    issuer: str


class Running:
    """A request in progress: what it waits for, and with which backend."""

    def __init__(self, task: asyncio.Task, pid: int = 0) -> None:
        self.task, self.what, self.pid = task, NOTHING, pid


class Api:
    """The app on the scratch database, and test connections beside it."""

    def __init__(self, engine, app_engine, proxy: Proxy) -> None:
        self.engine, self.factory = engine, async_sessionmaker(engine, expire_on_commit=False)
        self.app_engine, self.app_factory = app_engine, async_sessionmaker(app_engine, expire_on_commit=False)
        self.proxy, self.running = proxy, []
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")  # raises app errors

    async def session(self):
        async with self.app_factory() as session:
            yield session

    # --- requests

    async def issue(self, issuer: str, *, role: str, tenant_id: str = TARGET) -> httpx.Response:
        body = {"name": f"asked with {issuer[:20]}", "role": role}
        return await self.client.post(f"/v1/tenants/{tenant_id}/api-keys", json=body, headers={"X-API-Key": issuer})

    async def ask(self, issuer: str, plaintext: str = "") -> Request:
        """A request for a platform key that was accepted."""
        response = await asyncio.wait_for(self.issue(plaintext or issuer, role="admin"), WAIT)
        assert _answer(response) == PENDING
        return _request(response, issuer)

    async def approved(self, issuer: str) -> Request:
        """A platform key requested with ``issuer`` that a second person has approved."""
        request = await self.ask(issuer)
        assert _decision(await asyncio.wait_for(self.approve(request), WAIT)) == "executed"
        return request

    async def approve(self, request: Request, name: str = "bob") -> httpx.Response:
        """One of the two administrators, signed in just now, presses the button."""
        async with self.factory() as session:
            user = await session.scalar(select(DashboardUser).where(DashboardUser.username == name))
            token, row = await sessions.create_session(session, get_settings(), user, auth_method="local_password")
            headers = {"Cookie": f"{sessions.COOKIE_NAME}={token}",
                       csrf.HEADER_NAME: csrf.session_token(row.csrf_secret, row.session_id)}
            await session.commit()
        return await self.client.post(f"/dashboard/change-requests/{request.change_id}/approve", headers=headers)

    async def revoke(self, key_id: str, *, cascade: bool, tenant_id: str = HOME) -> httpx.Response:
        url = f"/v1/tenants/{tenant_id}/api-keys/{key_id}/revoke"
        return await self.client.post(url, json={"cascade": cascade}, headers={"X-API-Key": PLATFORM})

    async def sweep(self) -> None:
        async for session in self.session():
            await crs.expire_stale(session, get_settings())

    async def use(self, plaintext: str) -> tuple[int, str]:
        """Status and error code of the simplest authenticated request."""
        return _answer(await asyncio.wait_for(self.client.get("/v1/tenants", headers={"X-API-Key": plaintext}), WAIT))

    # --- order

    @asynccontextmanager
    async def hold(self, lock: int):
        """Yields the call that lets the others go on."""
        async with self.engine.connect() as connection:
            await connection.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock})
            yield connection.rollback

    @asynccontextmanager
    async def hold_row(self, request: Request):
        async with self.engine.connect() as connection:
            stmt = select(ChangeRequest.id).where(ChangeRequest.change_id == request.change_id).with_for_update()
            assert await connection.scalar(stmt)
            yield connection.rollback

    async def start(self, call) -> Running:
        """Start a request; return once it waits for a lock or has ended."""
        self.running.append(one := Running(asyncio.create_task(call)))
        return await self.moved(one)

    async def moved(self, one: Running, *, to: int | str | None = None) -> Running:
        """Return once ``one`` waits for another lock than before (for ``to``, if given), or has ended."""
        before = (one.pid, one.what)
        others = {other.pid for other in self.running if other is not one and not other.task.done()}
        deadline = asyncio.get_running_loop().time() + WAIT
        while not one.task.done():
            async with self.engine.connect() as connection:
                rows = (await connection.execute(WAITING)).all()
            waits = {(pid, lock if kind == "advisory" else ROW) for pid, kind, lock in rows if pid not in others}
            for pid, what in waits - {before}:
                if to in (None, what):
                    one.pid, one.what = pid, what
                    return one
            assert asyncio.get_running_loop().time() < deadline, "the request neither waited nor ended"
            await asyncio.sleep(0.01)
        one.pid, one.what = 0, NOTHING
        return one

    @asynccontextmanager
    async def approving(self, request: Request, *, until: int, aged: bool = False):
        """``request`` is stored as ``approved`` and its execution waits for ``until``. Yields it and the call that lets
        it go on. ``aged``: it was approved more than ten minutes ago, so a sweep would close it."""
        async with self.hold(_requester(request.issuer)) as begin:
            approval = await self.start(self.approve(request))
            assert approval.what == _requester(request.issuer), "the execution did not begin with the lock of the requester"
            if aged:
                await self.age(request)
            if until == approval.what:
                yield approval, begin
                return
            async with self.hold(until) as go_on:
                await begin()
                await self.moved(approval)
                assert approval.what == until, "the approval did not stop where the test needs it"
                yield approval, go_on

    async def cut(self, one: Running) -> None:
        """The server ends the connection of a request, and with it the transaction."""
        async with self.engine.connect() as connection:
            assert await connection.scalar(text("SELECT pg_terminate_backend(:pid)"), {"pid": one.pid}) is True

    # --- the database, always read in a new session and past the proxy

    async def add(self, *rows) -> None:
        async with self.factory() as session:
            session.add_all(rows)
            await session.commit()

    async def age(self, request: Request) -> None:
        async with self.engine.begin() as connection:
            await connection.execute(
                update(ChangeRequest).where(ChangeRequest.change_id == request.change_id)
                .values(decided_at=func.now() - crs.INTERRUPTED_AFTER - timedelta(minutes=1))
            )

    async def story(self, request: Request) -> tuple:
        """Status and error code of the request, its keys (usable or not), its events and those of its key."""
        async with self.factory() as session:
            row = await crs.get_change_request(session, request.change_id)
            keys = (await session.scalars(select(TenantApiKey).where(TenantApiKey.key_id == request.key_id))).all()
            assert all(key.key_hash == auth.hash_api_key(request.plaintext) for key in keys)
            assert (row.executed_at is not None) == (row.status == "executed")
            events = (await session.scalars(select(GovernanceEvent).order_by(GovernanceEvent.id))).all()
        steps = [e.event_type for e in events if (e.details or {}).get("change_id") == request.change_id]
        created = [e for e in events if e.event_type == "api_key.created" and e.details["key_id"] == request.key_id]
        return row.status, row.error_code, [auth.is_key_valid(key) for key in keys], steps, len(created)

    async def revoked(self, keys) -> list[tuple[str, str]]:
        """Every revocation event about one of ``keys``: the key and ``cascade_of``."""
        async with self.factory() as session:
            stmt = select(GovernanceEvent).where(GovernanceEvent.event_type == "api_key.revoked")
            events = (await session.scalars(stmt)).all()
        found = [(event.reason.split()[2], event.details.get("cascade_of", "")) for event in events]
        return sorted(item for item in found if item[0] in keys)

    async def nothing_left(self) -> bool:
        """No connection is checked out of the pool, no backend of the app has a transaction or a lock."""
        query = text("""
            SELECT count(*) FROM pg_stat_activity a WHERE a.datname = current_database() AND a.application_name = :app
            AND (a.state <> 'idle' OR EXISTS (SELECT 1 FROM pg_locks l WHERE l.pid = a.pid))""")
        deadline = asyncio.get_running_loop().time() + WAIT
        while asyncio.get_running_loop().time() < deadline:
            async with self.engine.connect() as connection:
                busy = await connection.scalar(query, {"app": APP})
            if busy == 0 and self.app_engine.pool.checkedout() == 0:
                return True
            await asyncio.sleep(0.02)
        return False


def _run(dsn: str, scenario):
    """``scenario(api)`` in a new event loop, with every request on the scratch database."""

    async def wrapper():
        proxy = Proxy(dsn)
        options = {"pool_size": 20, "hide_parameters": True}
        engine = create_async_engine(dsn, connect_args={"server_settings": SERVER_LIMITS}, **options)
        app_engine = create_async_engine(  # as app.infra.postgres.init_engine does
            await proxy.open(), pool_pre_ping=True,
            connect_args={"server_settings": {**SERVER_LIMITS, "application_name": APP}, "ssl": False}, **options
        )
        api = Api(engine, app_engine, proxy)
        app.dependency_overrides[get_session] = api.session
        app.dependency_overrides[get_state_store] = lambda: None  # no Redis; issuing a key does not use it
        try:
            async with api.client:
                return await asyncio.wait_for(scenario(api), LIMIT)
        finally:
            app.dependency_overrides.pop(get_session, None)
            app.dependency_overrides.pop(get_state_store, None)
            for one in api.running:
                one.task.cancel()
            await asyncio.wait_for(asyncio.gather(*(one.task for one in api.running), return_exceptions=True), WAIT)
            await proxy.close()
            await app_engine.dispose()
            await engine.dispose()

    return pg.run_async(wrapper)


def _answer(response: httpx.Response) -> tuple[int, str]:
    body = response.json()
    return response.status_code, body["error"]["code"] if isinstance(body, dict) and "error" in body else ""


def _request(response: httpx.Response, issuer: str) -> Request:
    body = response.json()
    key = body["api_key"]
    return Request(body["change_request"]["change_id"], key["key_id"], key["plaintext_key"], issuer)


def _decision(response: httpx.Response) -> str:
    """What the administrator reads after pressing the button: ``executed`` or an error code."""
    assert response.status_code == 303, response.text[:300]
    query = parse_qs(urlsplit(response.headers["location"]).query)
    if "message" in query:
        assert query["message"][0].endswith(" approved and executed.")
        return "executed"
    return re.search(r"(?:^|execution failed: )([a-z_]+)[.:]", query["error"][0]).group(1)


async def _end(*running: Running) -> list:
    return await asyncio.wait_for(asyncio.gather(*(one.task for one in running)), WAIT)


OK = (200, "")
PENDING = (202, "")
INVALID = (401, "invalid_api_key")

STALE, INTERRUPTED, ERROR = "change_request_stale", "change_request_interrupted", "change_request_execution_error"
UNKNOWN, DECIDED = "change_request_outcome_unknown", "change_request_not_pending"


def _steps(*names: str) -> list[str]:
    return [f"change_request.{name}" for name in names]


EXECUTED = ("executed", "", [True], _steps("created", "approved", "executed"), 1)
EXECUTED_THEN_REVOKED = ("executed", "", [False], _steps("created", "approved", "executed"), 1)
WAITS = ("pending", "", [], _steps("created"), 0)
OPEN = ("approved", "", [], _steps("created", "approved"), 0)


def _failed(code: str) -> tuple:
    return "failed", code, [], _steps("created", "approved", "failed"), 0


# --- one request, two approvals ---------------------------------------------------------------------------------------


def test_two_approvals_at_once_create_one_key(pg_dsn):
    """Both administrators have read ``pending``; the first one has not committed when the second one writes."""

    async def scenario(api):
        await api.add(_key("key_two"))
        request = await api.ask("key_two")
        async with api.hold(CHAIN) as go_on:
            first = await api.start(api.approve(request, "bob"))
            second = await api.start(api.approve(request, "carol"))
            waited_for = first.what, second.what
            await go_on()
            decisions = [_decision(response) for response in await _end(first, second)]
        async with api.factory() as session:
            decided_by = (await crs.get_change_request(session, request.change_id)).decided_by
        return decisions, await api.story(request), decided_by, await api.use(request.plaintext), waited_for

    decisions, story, decided_by, use, waited_for = _run(pg_dsn, scenario)
    assert decisions == ["executed", DECIDED]
    assert story == EXECUTED and decided_by == "user:bob" and use == OK
    assert waited_for == (CHAIN, ROW)


# --- five open requests per requester ---------------------------------------------------------------------------------


def test_two_requests_at_once_do_not_pass_the_limit(pg_dsn):
    """Four are open. The fifth is written but not committed when the sixth is counted; another requester goes on."""

    async def scenario(api):
        await api.add(_key("key_limit"), _key("key_other"))
        for _ in range(4):
            await api.ask("key_limit")
        async with api.hold(CHAIN) as go_on:
            fifth = await api.start(api.issue("key_limit", role="admin"))
            sixth = await api.start(api.issue("key_limit", role="admin"))
            other = await api.start(api.issue("key_other", role="admin"))
            waited_for = fifth.what, sixth.what, other.what
            await go_on()
            answers = [_answer(response) for response in await _end(fifth, sixth, other)]
        async with api.factory() as session:
            mine = ChangeRequest.requested_by == "key:key_limit", ChangeRequest.status == "pending"
            return answers, await session.scalar(select(func.count()).where(*mine)), waited_for

    answers, open_requests, waited_for = _run(pg_dsn, scenario)
    assert answers == [PENDING, (409, "too_many_pending_key_requests"), PENDING]
    assert open_requests == 5
    assert waited_for == (CHAIN, _requester("key_limit"), CHAIN)


def test_the_limit_holds_while_an_interrupted_request_is_closed(pg_dsn):
    """Closing one ends the caller's transaction, so it must happen before the lock that guards the limit is taken."""

    async def scenario(api):
        await api.add(_key("key_limit_2"), _key("key_interrupted"))
        old = await api.ask("key_interrupted")
        async with api.approving(old, until=_requester("key_interrupted")) as (approval, _):
            approval.task.cancel()
            await asyncio.wait([approval.task])
        for _ in range(4):
            await api.ask("key_limit_2")
        await api.age(old)
        async with api.hold(CHAIN) as go_on:
            fifth = await api.start(api.issue("key_limit_2", role="admin"))
            sixth = await api.start(api.issue("key_limit_2", role="admin"))
            await go_on()
            answers = [_answer(response) for response in await _end(fifth, sixth)]
        async with api.factory() as session:
            mine = ChangeRequest.requested_by == "key:key_limit_2", ChangeRequest.status == "pending"
            return sorted(answers), await session.scalar(select(func.count()).where(*mine)), (await api.story(old))[:2]

    answers, open_requests, old = _run(pg_dsn, scenario)
    assert answers == [PENDING, (409, "too_many_pending_key_requests")]
    assert open_requests == 5
    assert old == ("failed", INTERRUPTED)


# --- approval against revoking the issuer -----------------------------------------------------------------------------

REVOCATIONS = pytest.mark.parametrize("revocation", ["plain", "cascade", "cascade from above"])


async def _requesting_key(api: Api, prefix: str, revocation: str) -> tuple[Request, str, str, bool]:
    """A request, and the key to revoke: the requesting key, or the key that asked for the requesting key."""
    root = f"key_{prefix}_{revocation.replace(' ', '_')}"
    await api.add(_key(root))
    if revocation != "cascade from above":
        return await api.ask(root), root, root, revocation == "cascade"
    requesting = await api.approved(root)
    return await api.ask(requesting.key_id, requesting.plaintext), root, requesting.key_id, True


@REVOCATIONS
def test_an_approval_that_commits_before_the_revocation(pg_dsn, revocation):
    """A plain revocation leaves the new key valid, as every key issued earlier; a cascade revokes it too."""

    async def scenario(api):
        request, root, issuer, cascade = await _requesting_key(api, "first", revocation)
        async with api.approving(request, until=CHAIN) as (approval, go_on):  # the key is written, not committed
            revoke = await api.start(api.revoke(root, cascade=cascade))
            waited_for = revoke.what
            await go_on()
            approved, revoked = await _end(approval, revoke)
        events = await api.revoked({root, issuer, request.key_id})
        below = {issuer, request.key_id} - {root} if cascade else set()
        return (_decision(approved), _answer(revoked), await api.story(request), await api.use(request.plaintext), events,
                sorted([(root, ""), *((key, root) for key in below)]), waited_for, _issuer(issuer))

    approved, revoked, story, use, events, expected_events, waited_for, issuer = _run(pg_dsn, scenario)
    assert (approved, revoked) == ("executed", OK)
    assert (story, use) == ((EXECUTED, OK) if revocation == "plain" else (EXECUTED_THEN_REVOKED, INVALID))
    assert events == expected_events
    assert waited_for == issuer


@REVOCATIONS
def test_an_approval_that_commits_after_the_revocation_creates_no_key(pg_dsn, revocation):
    """The approval began while the requesting key was valid; the revocation is written, not committed, when it checks."""

    async def scenario(api):
        request, root, issuer, cascade = await _requesting_key(api, "second", revocation)
        async with api.approving(request, until=_requester(issuer)) as (approval, begin), api.hold(CHAIN) as go_on:
            revoke = await api.start(api.revoke(root, cascade=cascade))
            await begin()
            await api.moved(approval)
            waited_for = revoke.what, approval.what
            await go_on()
            approved, revoked = await _end(approval, revoke)
        return (_decision(approved), _answer(revoked), await api.story(request), await api.use(request.plaintext),
                waited_for, _issuer(issuer))

    approved, revoked, story, use, waited_for, issuer = _run(pg_dsn, scenario)
    assert (approved, revoked) == (STALE, OK)
    assert story == _failed(STALE) and use == INVALID
    assert waited_for == (CHAIN, issuer)


def test_a_cascade_goes_through_a_key_that_was_created_by_an_approval(pg_dsn):
    """The issuer of such a key is the requesting key, not the approver, and it has keys and open requests of its own."""

    async def scenario(api):
        await api.add(_key("key_tree"))
        platform = await api.approved("key_tree")
        below = (await asyncio.wait_for(api.issue(platform.plaintext, role="tenant_admin"), WAIT)).json()
        leaf = (await asyncio.wait_for(api.issue(below["plaintext_key"], role="viewer"), WAIT)).json()
        second = await api.ask(platform.key_id, platform.plaintext)
        plaintexts = ["key_tree", platform.plaintext, below["plaintext_key"], leaf["plaintext_key"]]
        before = [await api.use(plaintext) for plaintext in plaintexts]
        revoked = _answer(await asyncio.wait_for(api.revoke("key_tree", cascade=True), WAIT))
        after = [await api.use(plaintext) for plaintext in plaintexts]
        decision = _decision(await asyncio.wait_for(api.approve(second), WAIT))
        keys = [platform.key_id, below["key_id"], leaf["key_id"]]
        return before, revoked, after, await api.revoked({"key_tree", *keys}), keys, decision, await api.story(second)

    before, revoked, after, events, keys, decision, second = _run(pg_dsn, scenario)
    assert (before, revoked, after) == ([OK] * 4, OK, [INVALID] * 4)
    assert events == sorted([("key_tree", ""), *((key, "key_tree") for key in keys)])
    assert decision == STALE and second == _failed(STALE)


# --- the result of the last COMMIT is unknown -------------------------------------------------------------------------


@pytest.mark.parametrize("reachable", [True, False], ids=["database answers again", "database stays away"])
@pytest.mark.parametrize("lost", ["before", "after"])
def test_a_connection_lost_around_the_last_commit(pg_dsn, lost, reachable):
    """The request says what the database has. Without an answer nothing is concluded, and the sweep does it later."""

    async def scenario(api):
        issuer = f"key_lost_{lost}_{int(reachable)}"
        await api.add(_key(issuer))
        request = await api.ask(issuer)
        async with api.approving(request, until=CHAIN) as (approval, go_on):
            api.proxy.lose, api.proxy.down = lost, not reachable
            await go_on()
            [response] = await _end(approval)
        story = await api.story(request)
        api.proxy.down = False
        await api.sweep()
        too_early = await api.story(request)
        await api.age(request)
        await api.sweep()
        return _decision(response), story, too_early, await api.story(request), await api.use(request.plaintext)

    decision, story, too_early, closed, use = _run(pg_dsn, scenario)
    if lost == "after":
        assert (decision, story) == ("executed" if reachable else UNKNOWN, EXECUTED)
        assert closed == EXECUTED and use == OK
    else:
        assert (decision, story) == ((ERROR, _failed(ERROR)) if reachable else (UNKNOWN, OPEN))
        assert closed == _failed(ERROR if reachable else INTERRUPTED) and use == INVALID
    assert too_early == story


@pytest.mark.parametrize("end", ["takes effect", "is undone"])
def test_a_connection_lost_while_the_server_executes_the_commit(pg_dsn, end):
    """The lost transaction still holds the request; the answer waits for its end instead of guessing."""

    async def scenario(api):
        issuer = f"key_late_{end.split()[0]}"
        await api.add(_key(issuer))
        request = await api.ask(issuer)
        async with api.approving(request, until=CHAIN) as (approval, go_on), api.hold(GATE) as open_gate:
            api.proxy.lose = "during"
            await go_on()
            await api.moved(approval, to=GATE)  # the lost connection
            hangs = Running(approval.task, approval.pid)
            await api.moved(approval, to=ROW)  # the new one
            before = await api.story(request)
            await (open_gate() if end == "takes effect" else api.cut(hangs))
            [response] = await _end(approval)
        return before, _decision(response), await api.story(request), await api.use(request.plaintext)

    before, decision, story, use = _run(pg_dsn, scenario)
    assert before == OPEN
    if end == "takes effect":
        assert (decision, story, use) == ("executed", EXECUTED, OK)
    else:
        assert (decision, story, use) == (ERROR, _failed(ERROR), INVALID)


def test_a_request_that_stays_locked_is_answered_after_five_seconds_and_closed_later(pg_dsn):
    """Two requests at once: a failed execution whose request another session holds, and a lost ``COMMIT`` that hangs."""

    async def scenario(api):
        await api.add(_key("key_locked"), _key("key_hangs"))
        failed, hanging = await api.ask("key_locked"), await api.ask("key_hangs")
        clock = asyncio.get_running_loop().time
        async with api.hold(GATE) as open_gate:
            at_begin = api.approving(failed, until=_requester("key_locked"))
            async with at_begin as (first, begin), api.hold_row(failed) as let_go:
                assert _answer(await asyncio.wait_for(api.revoke("key_locked", cascade=False), WAIT)) == OK
                async with api.approving(hanging, until=CHAIN) as (second, go_on):
                    api.proxy.lose = "during"
                    await go_on()
                    await api.moved(second, to=GATE)
                    await api.moved(second, to=ROW)
                    started = clock()
                    await begin()
                    await api.moved(first, to=ROW)
                    waited_for = first.what, second.what
                    decisions = [_decision(response) for response in await _end(first, second)]
                    seconds = clock() - started
                stories = [await api.story(failed), await api.story(hanging)]
                await let_go()
            await open_gate()
        for request in (failed, hanging):
            await _until_unlocked(api, request)
            await api.age(request)
        await api.sweep()
        return decisions, seconds, stories, [await api.story(failed), await api.story(hanging)], waited_for

    decisions, seconds, stories, closed, waited_for = _run(pg_dsn, scenario)
    assert decisions == [UNKNOWN, UNKNOWN] and stories == [OPEN, OPEN]
    assert 4 < seconds < 14
    assert closed == [_failed(INTERRUPTED), EXECUTED]
    assert waited_for == (ROW, ROW)


async def _until_unlocked(api: Api, request: Request) -> None:
    async with api.hold_row(request):
        pass


# --- a sweep while an approval is finishing ---------------------------------------------------------------------------


@pytest.mark.parametrize("end", ["goes on", "is ended by the server"])
@pytest.mark.parametrize("hangs", [CHAIN, GATE], ids=["before COMMIT", "in COMMIT"])
def test_a_sweep_passes_by_a_last_commit_that_hangs(pg_dsn, hangs, end):
    """Approved more than ten minutes ago and still not finished: the sweep neither closes the request nor waits."""

    async def scenario(api):
        issuer = f"key_hang_{hangs == GATE}_{end.split()[0]}"
        await api.add(_key(issuer))
        request = await api.ask(issuer)
        async with api.approving(request, until=hangs, aged=True) as (approval, go_on):
            sweeps = [await api.start(api.sweep()) for _ in range(2)]
            waited_for = [sweep.what for sweep in sweeps]
            during = await api.story(request)
            if end != "goes on":
                await api.cut(approval)
            await go_on()
            [response, *_] = await _end(approval, *sweeps)
        story = await api.story(request)
        await api.sweep()
        return _decision(response), during, story, await api.story(request), await api.use(request.plaintext), waited_for

    decision, during, story, after, use, waited_for = _run(pg_dsn, scenario)
    assert during == OPEN
    if end == "goes on":
        assert (decision, story, use) == ("executed", EXECUTED, OK)
    else:
        assert (decision, story, use) == (ERROR, _failed(ERROR), INVALID)
    assert after == story
    assert waited_for == [NOTHING, NOTHING]


def test_a_sweep_that_closes_the_request_first_leaves_no_key(pg_dsn):
    """The execution began more than ten minutes ago. Two sweeps meet it before its last step: one closes the request,
    the other passes by, and the execution finds the request closed and undoes the key."""

    async def scenario(api):
        await api.add(_key("key_swept"))
        request = await api.ask("key_swept")
        async with api.approving(request, until=_requester("key_swept")) as (approval, begin):
            await api.sweep()
            too_early = await api.story(request)
            await api.age(request)
            async with api.hold(CHAIN) as go_on:
                first = await api.start(api.sweep())
                second = await api.start(api.sweep())
                await begin()
                await api.moved(approval)  # the key is written; the request belongs to the first sweep
                waited_for = first.what, second.what, approval.what
                await go_on()
                [response, *_] = await _end(approval, first, second)
        return too_early, _decision(response), await api.story(request), await api.use(request.plaintext), waited_for

    too_early, decision, story, use, waited_for = _run(pg_dsn, scenario)
    assert too_early == OPEN
    assert decision == INTERRUPTED and story == _failed(INTERRUPTED) and use == INVALID
    assert waited_for == (CHAIN, NOTHING, ROW)


# --- the HTTP request is cancelled ------------------------------------------------------------------------------------

MOMENTS = ["first commit", "requester lock", "issuer lock", "before COMMIT", "in COMMIT", "recording a failure"]


@asynccontextmanager
async def _stopped(api: Api, request: Request, moment: str):
    """An approval that waits at ``moment``."""
    issuer = request.issuer
    if moment == "first commit":
        async with api.hold(CHAIN):
            yield await api.start(api.approve(request))
    elif moment == "recording a failure":
        async with api.approving(request, until=_requester(issuer)) as (approval, begin), api.hold_row(request):
            assert _answer(await asyncio.wait_for(api.revoke(issuer, cascade=False), WAIT)) == OK
            await begin()
            yield await api.moved(approval)
    else:
        until = {"requester lock": _requester(issuer), "issuer lock": _issuer(issuer),
                 "before COMMIT": CHAIN, "in COMMIT": GATE}
        async with api.approving(request, until=until[moment]) as (approval, _):
            yield approval


@pytest.mark.parametrize("moment", MOMENTS)
def test_a_cancelled_approval_leaves_request_and_key_in_agreement(pg_dsn, moment):
    """The process stops the request. Nothing stays locked or checked out, and the sweep closes what was left open."""

    async def scenario(api):
        issuer = f"key_cancel_{moment.replace(' ', '_')}"
        await api.add(_key(issuer), _key(f"{issuer}_next"))
        request = await api.ask(issuer)
        async with _stopped(api, request, moment) as approval:
            waited_for = approval.what
            approval.task.cancel()
            await asyncio.wait_for(asyncio.wait([approval.task]), WAIT)
            cancelled = approval.task.cancelled()
        clean = await api.nothing_left()
        story = await api.story(request)
        await api.age(request)
        await api.sweep()
        closed = await api.story(request)
        if moment == "first commit":  # nothing was decided, so it can still be approved
            assert _decision(await asyncio.wait_for(api.approve(request, "carol"), WAIT)) == "executed"
            closed = await api.story(request)
        await api.approved(f"{issuer}_next")
        return cancelled, clean, story, closed, waited_for, issuer

    cancelled, clean, story, closed, waited_for, issuer = _run(pg_dsn, scenario)
    assert cancelled and clean
    undone = (OPEN, _failed(INTERRUPTED))
    # A COMMIT the server has begun takes effect, unless the driver's request to cancel it arrives first.
    allowed = {"first commit": [(WAITS, EXECUTED)], "in COMMIT": [(EXECUTED, EXECUTED), undone]}.get(moment, [undone])
    assert (story, closed) in allowed
    assert waited_for == {"first commit": CHAIN, "requester lock": _requester(issuer), "issuer lock": _issuer(issuer),
                          "before COMMIT": CHAIN, "in COMMIT": GATE, "recording a failure": ROW}[moment]


# --- everything at once -----------------------------------------------------------------------------------------------


def test_everything_at_once_leaves_no_valid_key_below_a_revoked_one(pg_dsn):
    """Nothing is held: approvals, a cascade, sweeps and new requests start together. No deadlock, and all agree."""

    async def scenario(api):
        rounds = []
        for number in range(4):
            issuer = f"key_free_{number}"
            await api.add(_key(issuer))
            requests = [await api.ask(issuer) for _ in range(3)]
            calls = [api.approve(request, name) for request in requests for name in APPROVERS]
            calls.insert(number, api.revoke(issuer, cascade=True))
            calls += [api.sweep(), api.sweep(), api.issue(issuer, role="admin"), api.issue(issuer, role="admin")]
            answers = await asyncio.wait_for(asyncio.gather(*calls), WAIT)
            decisions = [_decision(answer) for index, answer in enumerate(answers[:7]) if index != number]
            late = [_request(answer, issuer) for answer in answers[-2:] if _answer(answer) != INVALID]
            for request in late:
                decisions += [_decision(await asyncio.wait_for(api.approve(request), WAIT)), DECIDED]
            stories = [await api.story(request) for request in requests + late]
            rounds.append((_answer(answers[number]), decisions, stories))
        return rounds

    for revoked, decisions, stories in _run(pg_dsn, scenario):
        assert revoked == OK
        pairs = [sorted(decisions[index:index + 2]) for index in range(0, len(decisions), 2)]
        for pair, story in zip(pairs, stories, strict=True):
            assert (pair, story) in [
                (sorted(["executed", DECIDED]), EXECUTED_THEN_REVOKED), (sorted([STALE, DECIDED]), _failed(STALE))]
