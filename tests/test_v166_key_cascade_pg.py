"""v1.6.6 P3a: issuing and revoking keys at the same time through the API, on a real Postgres (plan D14).

``tests/test_v166_key_cascade.py`` checks the service functions; here every request goes through the app and has its own
session, so its own connection. No product function is replaced and no order depends on time. Three things fix it:

- ``Api.hold_commits``: a test connection holds the audit chain lock. A request that writes an event stops at its commit,
  with every row written and every lock of its own still held.
- ``Api.hold_key``: a test connection holds the lock of one key, so a cascade stops there in the middle of its walk.
- ``Api.start`` returns when the new request waits for a lock, and says for which one (``pg_locks``).

Tests compare the outcome first and what was waited for last. Every wait has a limit, also on the server."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

import httpx
import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.infra.postgres import get_session
from app.main import app
from app.models.access import DashboardUser
from app.models.agent_run import AgentRun
from app.models.approval_event import ApprovalEvent
from app.models.audit_chain import AuditChainEntry
from app.models.base import Base
from app.models.evaluation_review import EvaluationReview
from app.models.governance_event import GovernanceEvent
from app.models.retention import RetentionTombstone
from app.models.tenant import Tenant, TenantApiKey
from app.services import api_key_admin as admin
from app.services import audit_chain, auth
from tests import postgres_helpers as pg

pytestmark = pytest.mark.postgres

WAIT = 15  # one wait
LIMIT = 45  # one scenario
SERVER_LIMITS = {"lock_timeout": "20s", "statement_timeout": "30s", "idle_in_transaction_session_timeout": "40s"}

OWN = "t-own"
SECOND = "t-second"  # where a test needs to recognise one key of a tree in every table
PLATFORM = "key_platform"  # the administrator who revokes; nobody issued it and nobody revokes it
REFUSED = "refused by the test"

# Every table these requests reach (the last ones: the audit chain counts older rows once). Creating all tables of the
# app takes most of the time limit of this file on a busy disk; a missing table fails the request.
TABLES = (Tenant, TenantApiKey, GovernanceEvent, AuditChainEntry, DashboardUser, AgentRun, ApprovalEvent, EvaluationReview,
          RetentionTombstone)

# What a request waits for.
COMMIT, ISSUER, ROW, NOTHING = "commit", "issuer", "row", "nothing"
WAITING = text(
    """
    SELECT a.pid, l.locktype, (l.classid::bigint << 32) | l.objid::bigint AS lock
    FROM pg_stat_activity a JOIN pg_locks l ON l.pid = a.pid AND NOT l.granted
    WHERE a.datname = current_database()
    """
)


@pytest.fixture(scope="module")
def pg_dsn():
    """The tables come from the models: the migration has its own tests (``test_v166_key_expiry.py``)."""
    with pg.scratch_database("rh_v166_cascade_api") as dsn:
        async def seed(api):
            async with api.engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all, tables=[model.__table__ for model in TABLES])
            await api.add(*(Tenant(tenant_id=name, display_name=name, status="active") for name in (OWN, SECOND)))
            await api.add(_key(PLATFORM, role="admin"))
            async with api.engine.begin() as connection:
                await connection.execute(text(
                    f"CREATE FUNCTION refuse() RETURNS trigger LANGUAGE plpgsql AS $$BEGIN RAISE EXCEPTION '{REFUSED}'; END$$"
                ))

        _run(dsn, seed)
        yield dsn


@pytest.fixture(autouse=True)
def _authentication_on(monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("API_KEYS", "")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _key(key_id: str, issued_by: str | None = None, *, role: str = "tenant_admin", tenant_id: str = OWN) -> TenantApiKey:
    """An active key that may issue others; its plaintext is its ``key_id``."""
    return TenantApiKey(
        key_id=key_id, tenant_id=tenant_id, name=f"name of {key_id}", key_prefix=key_id[:8], role=role, status="active",
        key_hash=auth.hash_api_key(key_id), revoked=False, issued_by_key_id=issued_by,
    )


def _chain(prefix: str, *, middle_tenant: str = OWN) -> list[TenantApiKey]:
    """``a`` issued ``b``, ``b`` issued ``c``."""
    return [_key(f"{prefix}a"), _key(f"{prefix}b", f"{prefix}a", tenant_id=middle_tenant), _key(f"{prefix}c", f"{prefix}b")]


# parent of every key; "a" is the root
BRANCHES = {"a": None, "b1": "a", "b2": "a", "c1": "b1", "c2": "b1", "c3": "b2", "d1": "c1"}


def _branched(prefix: str) -> list[TenantApiKey]:
    return [_key(f"{prefix}{name}", parent and f"{prefix}{parent}") for name, parent in BRANCHES.items()]


class Api:
    """The app on the scratch database, and test connections beside it."""

    def __init__(self, engine) -> None:
        self.engine, self.factory = engine, async_sessionmaker(engine, expire_on_commit=False)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")  # raises app errors

    async def session(self):
        async with self.factory() as session:
            yield session

    # --- requests

    async def issue(self, issuer: str, *, role: str = "viewer", tenant_id: str = OWN) -> httpx.Response:
        body = {"name": f"issued with {issuer}", "role": role}
        return await self.client.post(f"/v1/tenants/{tenant_id}/api-keys", json=body, headers={"X-API-Key": issuer})

    async def revoke(self, key_id: str, *, cascade: bool) -> httpx.Response:
        body = {"json": {"cascade": True}} if cascade else {}
        url = f"/v1/tenants/{OWN}/api-keys/{key_id}/revoke"
        return await self.client.post(url, headers={"X-API-Key": PLATFORM}, **body)

    async def use(self, plaintext: str) -> tuple[int, str]:
        """Status and error code of the simplest authenticated request."""
        return _answer(await asyncio.wait_for(self.client.get("/v1/tenants", headers={"X-API-Key": plaintext}), WAIT))

    # --- order

    @asynccontextmanager
    async def hold_commits(self):
        """Yields the call that lets the commits go on."""
        async with self.engine.connect() as connection:
            await connection.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": audit_chain.LOCK_KEY})
            yield connection.rollback

    @asynccontextmanager
    async def hold_key(self, key_id: str):
        async with self.factory() as session:
            await admin.lock_issuer(session, key_id)
            yield session.rollback

    async def waiting(self) -> dict[int, str]:
        """What every waiting backend of this database waits for."""
        async with self.engine.connect() as connection:
            rows = (await connection.execute(WAITING)).all()
        advisory = {pid: COMMIT if lock == audit_chain.LOCK_KEY else ISSUER for pid, kind, lock in rows if kind == "advisory"}
        return {pid: advisory.get(pid, ROW) for pid, _, _ in rows}

    async def start(self, call) -> tuple[asyncio.Task, str, int]:
        """Start a request; return once it waits for a lock or has ended: the task, what it waits for, its backend."""
        before = set(await self.waiting())
        task = asyncio.create_task(call)
        deadline = asyncio.get_running_loop().time() + WAIT
        while not task.done():
            new = [(what, pid) for pid, what in (await self.waiting()).items() if pid not in before]
            if new:
                return task, *new[0]
            assert asyncio.get_running_loop().time() < deadline, "the request neither waited nor ended"
            await asyncio.sleep(0.01)
        return task, NOTHING, 0

    async def cut(self, pid: int) -> None:
        """The connection of a request is lost."""
        async with self.engine.connect() as connection:
            assert await connection.scalar(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid}) is True

    @asynccontextmanager
    async def refuse(self, table: str, when: str):
        """The database refuses rows of the tenant ``SECOND`` in ``table``."""
        async with self.engine.begin() as connection:
            await connection.execute(text(
                f"CREATE {when} ON {table} {'DEFERRABLE INITIALLY DEFERRED ' if 'CONSTRAINT' in when else ''}"
                f"FOR EACH ROW WHEN (NEW.tenant_id = '{SECOND}') EXECUTE FUNCTION refuse()"
            ))
        try:
            yield
        finally:
            async with self.engine.begin() as connection:
                await connection.execute(text(f"DROP TRIGGER refuse_second ON {table}"))

    # --- the database, always read in a new session

    async def add(self, *rows) -> None:
        async with self.factory() as session:
            session.add_all(rows)
            await session.commit()

    async def everything(self) -> dict[str, list[tuple]]:
        """Every column of every key, event and audit chain entry."""
        found = {}
        async with self.factory() as session:
            for table in (TenantApiKey.__table__, GovernanceEvent.__table__, AuditChainEntry.__table__):
                rows = await session.execute(select(table).order_by(*table.primary_key))
                found[table.name] = [tuple(row) for row in rows]
        return found

    async def tree(self, root: str) -> dict[str, bool]:
        """``{key_id: usable}`` of the root and every key below it, at any depth."""
        query = """
            WITH RECURSIVE tree AS (
                SELECT key_id, status, revoked, revoked_at FROM tenant_api_keys WHERE key_id = :root
                UNION
                SELECT k.key_id, k.status, k.revoked, k.revoked_at
                FROM tenant_api_keys k JOIN tree t ON k.issued_by_key_id = t.key_id
            ) SELECT * FROM tree"""
        async with self.engine.connect() as connection:
            rows = (await connection.execute(text(query), {"root": root})).all()
        assert {row[1:3] + (row[3] is not None,) for row in rows} <= {("active", False, False), ("revoked", True, True)}
        return {row[0]: not row[2] for row in rows}

    async def events(self, event_type: str, keys) -> list[str]:
        """The key of every such event about one of ``keys``, sorted: a key with two events is there twice."""
        async with self.factory() as session:
            reasons = await session.scalars(select(GovernanceEvent.reason).where(GovernanceEvent.event_type == event_type))
            return sorted(reason.split()[2] for reason in reasons if reason.split()[2] in set(keys))


def _run(dsn: str, scenario):
    """``scenario(api)`` in a new event loop, with every request on the scratch database."""

    async def wrapper():
        engine = create_async_engine(dsn, pool_size=20, connect_args={"server_settings": SERVER_LIMITS})
        api = Api(engine)
        app.dependency_overrides[get_session] = api.session
        try:
            async with api.client:
                return await asyncio.wait_for(scenario(api), LIMIT)
        finally:
            app.dependency_overrides.pop(get_session, None)
            await engine.dispose()

    return pg.run_async(wrapper)


def _answer(response: httpx.Response) -> tuple[int, str]:
    body = response.json()
    return response.status_code, body["error"]["code"] if isinstance(body, dict) and "error" in body else ""


async def _end(*tasks):
    return await asyncio.wait_for(asyncio.gather(*tasks), WAIT)


OK = (200, "")
INVALID = (401, "invalid_api_key")


# --- a cascade that fails leaves nothing behind -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("table", "when"),
    [
        ("governance_events", "TRIGGER refuse_second BEFORE INSERT"),
        ("tenant_api_keys", "TRIGGER refuse_second BEFORE UPDATE"),
        ("audit_chain_entries", "TRIGGER refuse_second BEFORE INSERT"),
        ("tenant_api_keys", "CONSTRAINT TRIGGER refuse_second AFTER UPDATE"),
    ],
    ids=["second event", "second key", "second chain entry", "COMMIT"],
)
def test_a_cascade_the_database_refuses_in_the_middle_changes_nothing(pg_dsn, request, table, when):
    """The key in the middle is refused: by its event, its row, its audit chain entry, and by ``COMMIT`` itself."""
    prefix = f"key_refused_{request.node.callspec.id.replace(' ', '_')}_"
    keys = [f"{prefix}{name}" for name in "abc"]

    async def scenario(api):
        await api.add(*_chain(prefix, middle_tenant=SECOND))
        before = await api.everything()
        async with api.refuse(table, when):
            with pytest.raises(DBAPIError, match=REFUSED):
                await asyncio.wait_for(api.revoke(keys[0], cascade=True), WAIT)
            after = await api.everything()
            usable = [await api.use(key) for key in keys]
        again = _answer(await asyncio.wait_for(api.revoke(keys[0], cascade=True), WAIT))
        return before, after, usable, again, await api.tree(keys[0]), await api.events("api_key.revoked", keys)

    before, after, usable, again, tree, events = _run(pg_dsn, scenario)
    assert after == before and usable == [OK] * 3
    assert again == OK and tree == dict.fromkeys(keys, False) and events == keys  # nothing was in the way of a second try


@pytest.mark.parametrize("moment", ["in the walk", "before COMMIT"])
def test_a_cascade_that_loses_its_connection_changes_nothing(pg_dsn, moment):
    prefix = f"key_lost_{moment.split()[0]}_"
    keys = [f"{prefix}{name}" for name in "abc"]

    async def scenario(api):
        await api.add(*_chain(prefix))
        before = await api.everything()
        async with (api.hold_key(keys[2]) if moment == "in the walk" else api.hold_commits()):
            cascade, waited_for, pid = await api.start(api.revoke(keys[0], cascade=True))
            await api.cut(pid)
            with pytest.raises(DBAPIError) as caught:
                await _end(cascade)
        after = await api.everything()
        again = _answer(await asyncio.wait_for(api.revoke(keys[0], cascade=True), WAIT))
        events = await api.events("api_key.revoked", keys)
        return before, after, caught.value.connection_invalidated, again, await api.tree(keys[0]), events, waited_for

    before, after, lost, again, tree, events, waited_for = _run(pg_dsn, scenario)
    assert after == before and lost is True
    assert again == OK and tree == dict.fromkeys(keys, False) and events == keys
    assert waited_for == (ISSUER if moment == "in the walk" else COMMIT)


# --- issuing with a key while it is revoked ---------------------------------------------------------------------------

ISSUERS = pytest.mark.parametrize("issuer", ["a", "c"], ids=["root issues", "last key issues"])


@ISSUERS
def test_a_key_issued_just_before_the_cascade_is_revoked_by_it(pg_dsn, issuer):
    prefix = f"key_before_{issuer}_"
    keys = [f"{prefix}{name}" for name in "abc"]

    async def scenario(api):
        await api.add(*_chain(prefix))
        async with api.hold_commits() as go_on:
            issue, *_ = await api.start(api.issue(f"{prefix}{issuer}"))  # the child is written, not committed
            cascade, waited_for, _ = await api.start(api.revoke(keys[0], cascade=True))
            await go_on()
            issued, revoked = await _end(issue, cascade)
        child = issued.json()
        everyone = [*keys, child["key_id"]]
        return (_answer(issued), _answer(revoked), everyone, await api.tree(keys[0]), await api.use(child["plaintext_key"]),
                await api.events("api_key.revoked", everyone), waited_for)

    issued, revoked, everyone, tree, child_use, events, waited_for = _run(pg_dsn, scenario)
    assert (issued, revoked) == (OK, OK)
    assert tree == dict.fromkeys(everyone, False) and child_use == INVALID
    assert events == sorted(everyone)
    assert waited_for == ISSUER


@ISSUERS
@pytest.mark.parametrize("cascade", [True, False], ids=["cascade", "single"])
def test_a_key_that_is_being_revoked_issues_nothing(pg_dsn, issuer, cascade):
    """The issuing request has passed authentication: the revocation is not committed when it begins."""
    prefix = f"key_during_{issuer}_{int(cascade)}_"
    caller = f"{prefix}{issuer}"

    async def scenario(api):
        await api.add(*_chain(prefix))
        async with api.hold_commits() as go_on:
            revoke, *_ = await api.start(api.revoke(f"{prefix}a" if cascade else caller, cascade=cascade))
            issue, waited_for, _ = await api.start(api.issue(caller))
            await go_on()
            revoked, issued = await _end(revoke, issue)
        names = {key.name for key in await _keys_issued_by(api, caller)}
        created = [event for event in (await api.everything())["governance_events"] if f"key:{caller}" in event]
        return _answer(revoked), _answer(issued), names, created, waited_for

    revoked, issued, names, created, waited_for = _run(pg_dsn, scenario)
    assert (revoked, issued) == (OK, INVALID)
    assert f"issued with {caller}" not in names and created == []
    assert waited_for == ISSUER


async def _keys_issued_by(api: Api, issuer: str) -> list[TenantApiKey]:
    async with api.factory() as session:
        return list(await session.scalars(select(TenantApiKey).where(TenantApiKey.issued_by_key_id == issuer)))


@pytest.mark.parametrize("end", ["refused", "connection lost"])
def test_a_cascade_does_not_count_a_key_whose_issue_is_rolled_back(pg_dsn, end):
    """The cascade waits for the issuing request, which then fails. The cascade goes on and finds only the old keys."""
    prefix = f"key_undone_{end.split()[0]}_"
    keys = [f"{prefix}{name}" for name in "ab"]

    async def scenario(api):
        await api.add(_key(keys[0], role="admin"), _key(keys[1], keys[0]))
        async with api.refuse("audit_chain_entries", "TRIGGER refuse_second BEFORE INSERT"), api.hold_commits() as go_on:
            issue, _, pid = await api.start(api.issue(keys[0], tenant_id=SECOND))
            cascade, waited_for, _ = await api.start(api.revoke(keys[0], cascade=True))
            await (go_on() if end == "refused" else api.cut(pid))
            with pytest.raises(DBAPIError) as caught:
                await _end(issue)
            await go_on()
            [revoked] = await _end(cascade)
        children = {key.key_id for key in await _keys_issued_by(api, keys[0])}
        created = [event for event in (await api.everything())["governance_events"] if f"key:{keys[0]}" in event]
        return (REFUSED in str(caught.value), caught.value.connection_invalidated, _answer(revoked), children, created,
                await api.tree(keys[0]), await api.events("api_key.revoked", keys), waited_for)

    refused, lost, revoked, children, created, tree, events, waited_for = _run(pg_dsn, scenario)
    assert (refused, lost) == ((True, False) if end == "refused" else (False, True))
    assert children == {keys[1]} and created == []
    assert revoked == OK and tree == dict.fromkeys(keys, False) and events == keys
    assert waited_for == ISSUER


WORKERS = ("b2", "c2", "c3", "d1")  # the keys of BRANCHES that several workers issue with; three of them are leaves
MOST_PER_WORKER = 100  # all of them together stay below CASCADE_MAX_KEYS


@pytest.mark.parametrize("round_", range(3))
def test_a_cascade_leaves_no_valid_key_while_workers_issue_at_the_leaves(pg_dsn, round_):
    """Every worker issues until it is refused, in turn with its own key and with the key it has just issued."""
    prefix = f"key_workers_{round_}_"

    async def scenario(api):
        await api.add(*_branched(prefix))
        issued: dict[str, list[dict]] = {name: [] for name in WORKERS}
        all_busy = asyncio.Event()

        async def worker(name: str) -> tuple[int, str]:
            mine = issued[name]
            while len(mine) < MOST_PER_WORKER:
                own_turn = len(mine) % 2 == 0
                caller = f"{prefix}{name}" if own_turn else mine[-1]["plaintext_key"]
                response = await api.issue(caller, role="tenant_admin" if own_turn else "viewer")
                if response.status_code != 200:
                    return _answer(response)
                mine.append(response.json())
                if all(len(keys) >= 3 for keys in issued.values()):
                    all_busy.set()
            return OK

        workers = [asyncio.create_task(worker(name)) for name in WORKERS]
        await asyncio.wait_for(all_busy.wait(), WAIT)
        [revoked] = await _end(api.revoke(f"{prefix}a", cascade=True))
        last_answers = await _end(*workers)
        new = [key for keys in issued.values() for key in keys]
        everyone = [f"{prefix}{name}" for name in BRANCHES] + [key["key_id"] for key in new]
        return (_answer(revoked), last_answers, await api.tree(f"{prefix}a"), everyone,
                {await api.use(key["plaintext_key"]) for key in new},
                await api.events("api_key.revoked", everyone), await api.events("api_key.created", everyone), len(new))

    revoked, last_answers, tree, everyone, uses, events, created, count = _run(pg_dsn, scenario)
    assert revoked == OK
    assert [key_id for key_id, usable in tree.items() if usable] == []
    assert set(tree) == set(everyone) and uses == {INVALID}  # every key that was handed out, and no other
    assert last_answers == [INVALID] * len(WORKERS)  # each worker was still issuing when the cascade reached it
    assert events == sorted(everyone) and len(created) == count


# --- two revocations at once ------------------------------------------------------------------------------------------


def test_the_same_revoke_twice_at_once_writes_one_event(pg_dsn):
    key_id = "key_twice"

    async def scenario(api):
        await api.add(_key(key_id))
        async with api.hold_commits() as go_on:
            first, *_ = await api.start(api.revoke(key_id, cascade=False))
            second, waited_for, _ = await api.start(api.revoke(key_id, cascade=False))
            await go_on()
            answers = await _end(first, second)
        return answers, await api.events("api_key.revoked", [key_id]), waited_for

    (first, second), events, waited_for = _run(pg_dsn, scenario)
    assert (_answer(first), _answer(second)) == (OK, OK)
    assert events == [key_id]
    assert first.json()["revoked"] is True and second.json() == first.json()  # also the same revoked_at
    assert waited_for == ISSUER


@pytest.mark.parametrize(("outer", "inner"), [("a", "b1"), ("a", "c1"), ("b1", "c1")])
def test_overlapping_cascades_stopped_at_every_key_do_not_deadlock(pg_dsn, outer, inner):
    """Every key of the tree is held once for each start order, so both walks stop at every place they can meet."""

    async def scenario(api):
        rounds = []
        for number, (held, first) in enumerate((held, first) for held in BRANCHES for first in (outer, inner)):
            prefix = f"key_meet_{outer}_{inner}_{number}_"
            await api.add(*_branched(prefix))
            async with api.hold_key(f"{prefix}{held}") as let_go:
                one, *_ = await api.start(api.revoke(f"{prefix}{first}", cascade=True))
                two, *_ = await api.start(api.revoke(f"{prefix}{inner if first == outer else outer}", cascade=True))
                both_wait = not one.done() and not two.done()
                await let_go()
                answers = {_answer(response) for response in await _end(one, two)}
            tree = await api.tree(f"{prefix}{outer}")
            events = await api.events("api_key.revoked", [f"{prefix}{name}" for name in BRANCHES])
            rounds.append((held, both_wait, answers, tree, events))
        return rounds

    rounds = _run(pg_dsn, scenario)
    for held, _, answers, tree, events in rounds:
        assert answers == {OK} and not any(tree.values()) and events == sorted(tree), held
    # A key of both trees stops both walks, whichever starts first. (Another key can too: the walk it stops holds locks.)
    in_both = {"b1": {"b1", "c1", "c2", "d1"}, "c1": {"c1", "d1"}}[inner]
    assert [both_wait for held, both_wait, *_ in rounds if held in in_both] == [True] * 2 * len(in_both)


def test_many_overlapping_cascades_at_once_change_each_key_once(pg_dsn):
    """Nothing is held: five requests start together, in another order each round."""
    roots = ["a", "b1", "c1", "a", "b1"]

    async def scenario(api):
        rounds = []
        for number in range(12):
            prefix = f"key_free_{number}_"
            await api.add(*_branched(prefix))
            order = roots[number % 5:] + roots[:number % 5]
            answers = await _end(*(api.revoke(f"{prefix}{root}", cascade=True) for root in order))
            tree = await api.tree(f"{prefix}a")
            rounds.append(({_answer(answer) for answer in answers}, tree, await api.events("api_key.revoked", tree)))
        return rounds

    for answers, tree, events in _run(pg_dsn, scenario):
        assert answers == {OK} and len(tree) == len(BRANCHES) and not any(tree.values()) and events == sorted(tree)


# --- authentication ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("cascade", [True, False], ids=["cascade", "single"])
def test_a_key_works_until_its_revocation_is_committed_and_not_once_more(pg_dsn, cascade):
    prefix = f"key_auth_{int(cascade)}_"
    keys = [f"{prefix}{name}" for name in "abc"]

    async def scenario(api):
        await api.add(*_chain(prefix))
        async with api.hold_commits() as go_on:
            revoke, waited_for, _ = await api.start(api.revoke(keys[0], cascade=cascade))
            during = [await api.use(key) for key in keys]  # authentication takes no lock, so it does not wait either
            still_waiting = not revoke.done()
            await go_on()
            [revoked] = await _end(revoke)
            # The next requests, five at once, so that they use several connections of the pool.
            after = [set(await _end(*(api.use(key) for _ in range(5)))) for key in keys]
        return waited_for, still_waiting, during, _answer(revoked), after

    waited_for, still_waiting, during, revoked, after = _run(pg_dsn, scenario)
    assert (waited_for, still_waiting) == (COMMIT, True)
    assert during == [OK] * 3 and revoked == OK
    assert after == ([{INVALID}] * 3 if cascade else [{INVALID}, {OK}, {OK}])
