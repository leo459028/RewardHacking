"""v1.6.6 P4.1: the API key CLI: expiry, ``revoke``, ``replace`` and what ``list`` / ``audit-scope`` show (plan D16).

Every write is checked in a new session, and "nothing changed" compares every column of the keys, the governance events
and the audit chain. The plaintext may appear on stdout once, after the commit, and nowhere else. The Postgres part
(``@pytest.mark.postgres``) covers a replacement and a revocation of the same key at the same time.

``--cascade`` is tested here up to the service call; the walk itself belongs to ``tests/test_v166_key_cascade.py``."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import insert, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.jobs import api_keys as cli
from app.models.audit_chain import AuditChainEntry
from app.models.base import Base
from app.models.governance_event import GovernanceEvent
from app.models.tenant import Tenant, TenantApiKey
from app.services import api_key_admin, audit_chain, auth
from app.services.api_key_admin import ApiKeyActor, ApiKeyAdminError, RevokeResult
from app.services.auth import AuthContext
from tests import postgres_helpers as pg

ROOT = Path(__file__).resolve().parents[1]
OWN = "t-own"
PAUSED = "t-paused"
DAY = timedelta(days=1)
PLATFORM = ("admin", "super_admin")
OUTPUT_FAILED = 3
PLAINTEXT = re.compile(r"rg_[A-Za-z0-9_-]{6,}")  # longer than the five characters of a ``key_prefix``
ISSUED_ID = re.compile(r"key_[0-9a-f]{12}\b")


@pytest.fixture(autouse=True)
def _fresh_settings():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _key(key_id: str, **columns) -> TenantApiKey:
    return TenantApiKey(**{"key_id": key_id, "tenant_id": OWN, "name": f"name of {key_id}", "key_prefix": "rg_abcde",
                           "key_hash": auth.hash_api_key(key_id), "role": "viewer", "status": "active", "revoked": False,
                           **columns})


def _rows() -> list:
    now = datetime.now(timezone.utc)
    return [
        Tenant(tenant_id=OWN, display_name=OWN, status="active"),
        Tenant(tenant_id=PAUSED, display_name=PAUSED, status="disabled"),
        _key("key_old", role="admin", name="deploy"),
        _key("key_expired", role="admin", expires_at=now - DAY),
        _key("key_soon", expires_at=now + DAY, issued_by_key_id="key_old"),
        _key("key_gone", status="revoked", revoked=True, revoked_at=now - DAY),
        _key("key_gone_expired", status="revoked", revoked=True, revoked_at=now - DAY, expires_at=now - DAY),
        _key("key_disabled", status="disabled"),
        _key("key_paused", tenant_id=PAUSED),
    ]


def _work(factory, work):
    """``work(session)`` in a new session."""

    async def scenario():
        async with factory() as session:
            return await work(session)

    return asyncio.run(scenario())


def _add(factory, *rows) -> None:
    async def work(session):
        session.add_all(rows)
        await session.commit()

    _work(factory, work)


@pytest.fixture
def db(session_factory):
    _add(session_factory, *_rows())
    return session_factory


async def _read_all(session) -> dict[str, list[dict]]:
    async def rows(model, order):
        return [dict(row._mapping) for row in await session.execute(select(*model.__table__.columns).order_by(order))]

    return {
        "keys": await rows(TenantApiKey, TenantApiKey.id),
        "events": await rows(GovernanceEvent, GovernanceEvent.id),
        "chain": await rows(AuditChainEntry, AuditChainEntry.seq),
    }


def _snapshot(factory) -> dict[str, list[dict]]:
    return _work(factory, _read_all)


def _keys(factory) -> dict[str, dict]:
    return {row["key_id"]: row for row in _snapshot(factory)["keys"]}


def _events(factory) -> list[tuple[str, str, str]]:
    """``(event type, actor, key)`` of every event, in the order written."""
    return [(row["event_type"], row["user_id"], row["details"]["key_id"]) for row in _snapshot(factory)["events"]]


def _utc(value: datetime | None) -> datetime | None:
    return value.replace(tzinfo=timezone.utc) if value is not None and value.tzinfo is None else value


def _run(factory, capsys, *arguments: str) -> tuple[int, dict]:
    code = cli.main(list(arguments), settings=get_settings(), session_factory=factory)
    captured = capsys.readouterr()
    assert captured.err == ""
    [line] = captured.out.splitlines()
    payload = json.loads(line)
    # Whatever the field is called: no plaintext but the one of ``plaintext_key``, no ID of a key that does not exist.
    assert PLAINTEXT.findall(line) == ([payload["plaintext_key"]] if "plaintext_key" in payload else [])
    assert set(ISSUED_ID.findall(line)) <= set(_keys(factory))
    return code, payload


def _refused(factory, capsys, *arguments: str) -> str:
    before = _snapshot(factory)
    code, payload = _run(factory, capsys, *arguments)
    assert (code, set(payload)) == (2, {"action", "error"})
    assert payload["action"] == arguments[0]
    assert payload["error"]["message"] not in {"", payload["error"]["code"]}
    assert _snapshot(factory) == before, "a refused command changed the database"
    return payload["error"]["code"]


def _listed(factory, capsys, *flags: str) -> dict[str, dict]:
    code, payload = _run(factory, capsys, "list", *flags)
    assert code == 0
    return {row["key_id"]: row for row in payload["api_keys"]}


# --- create ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("role", "flags", "days"), [
    ("admin", (), 30), ("super_admin", (), 30), ("admin", ("--expires-in-days", "90"), 90),
    ("viewer", (), None), ("viewer", ("--expires-in-days", "1"), 1), ("tenant_admin", ("--expires-in-days", "365"), 365),
])
def test_create_sets_and_shows_the_expiry(db, capsys, role, flags, days):
    before = datetime.now(timezone.utc)
    code, payload = _run(db, capsys, "create", "--tenant", OWN, "--role", role, "--name", "n", *flags)
    assert code == 0
    stored = _keys(db)[payload["api_key"]["key_id"]]
    assert stored["key_hash"] == auth.hash_api_key(payload["plaintext_key"])
    assert payload["api_key"]["issued_by_key_id"] == stored["issued_by_key_id"] == "cli"
    expires_at = _utc(stored["expires_at"])
    if days is None:
        assert expires_at is None and payload["api_key"]["expires_at"] is None
    else:
        assert before + days * DAY <= expires_at <= datetime.now(timezone.utc) + days * DAY
        assert _utc(datetime.fromisoformat(payload["api_key"]["expires_at"])) == expires_at


@pytest.mark.parametrize(("role", "days", "code"), [
    ("admin", "91", "expires_too_far"), ("admin", "120", "expires_too_far"), ("viewer", "366", "expires_too_far"),
    ("viewer", "400", "expires_too_far"), ("admin", "0", "invalid_expires_in_days"), ("viewer", "-1", "invalid_expires_in_days"),
])
def test_the_limits_also_hold_for_the_cli(db, capsys, role, days, code):
    assert _refused(db, capsys, "create", "--tenant", OWN, "--role", role, "--name", "n", "--expires-in-days", days) == code
    assert _refused(db, capsys, "replace", "--key-id", "key_old", "--role", role, "--expires-in-days", days, "--yes") == code
    assert _refused(db, capsys, "replace", "--key-id", "key_old", "--role", role, "--expires-in-days", days) == code


# --- revoke ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("key_id", ["key_old", "key_expired", "key_disabled", "key_paused"])
def test_revoke_previews_and_then_revokes_once(db, capsys, key_id):
    before = _snapshot(db)
    code, preview = _run(db, capsys, "revoke", "--key-id", key_id)
    assert (code, preview["executed"], preview["cascade"], preview["would_revoke_key_ids"]) == (0, False, False, [key_id])
    assert "revoked_key_ids" not in preview and "--yes" in preview["notice"]
    assert (preview["api_key"]["key_id"], preview["api_key"]["revoked_at"]) == (key_id, None)
    assert _snapshot(db) == before

    code, done = _run(db, capsys, "revoke", "--key-id", key_id, "--yes")
    assert (code, done["executed"], done["revoked_key_ids"]) == (0, True, [key_id])
    assert (done["api_key"]["status"], done["api_key"]["revoked_at"] is None) == ("revoked", False)
    after = _snapshot(db)
    changed = [row["key_id"] for old, row in zip(before["keys"], after["keys"], strict=True) if old != row]
    assert changed == [key_id]
    stored = _keys(db)[key_id]
    assert (stored["status"], stored["revoked"], stored["revoked_at"] is None) == ("revoked", True, False)
    assert _events(db) == [("api_key.revoked", "cli", key_id)]
    assert [row["entry_type"] for row in after["chain"]] == ["genesis", "governance_event"]

    code, again = _run(db, capsys, "revoke", "--key-id", key_id, "--yes")
    assert (code, again["executed"], again["revoked_key_ids"]) == (0, True, [])
    assert "already revoked" in again["notice"]
    code, preview = _run(db, capsys, "revoke", "--key-id", key_id)
    assert (code, preview["executed"], preview["would_revoke_key_ids"]) == (0, False, [])
    assert "already revoked" in preview["notice"] and "--yes" not in preview["notice"]
    assert _snapshot(db) == after


def test_revoke_of_an_unknown_key_is_refused(db, capsys):
    for flags in ((), ("--yes",)):
        assert _refused(db, capsys, "revoke", "--key-id", "key_missing", *flags) == "api_key_not_found"


@pytest.fixture
def cascade_service(monkeypatch):
    """A service that accepts ``cascade`` (interface of plan 10.3): it revokes the key and its direct children."""
    calls = []

    async def revoke(session, *, actor, key_id, cascade=False, commit=True):
        calls.append({"actor": actor, "key_id": key_id, "cascade": cascade, "commit": commit})
        result = await api_key_admin.revoke_api_key(session, actor=actor, key_id=key_id, commit=False)
        ids = list(result.revoked_key_ids)
        if cascade:
            children = await session.scalars(select(TenantApiKey.key_id).where(TenantApiKey.issued_by_key_id == key_id))
            for child in children.all():
                ids += (await api_key_admin.revoke_api_key(session, actor=actor, key_id=child, commit=False)).revoked_key_ids
        return RevokeResult(revoked_key_ids=tuple(ids))

    monkeypatch.setattr(cli, "revoke_api_key", revoke)
    return calls


def test_cascade_is_passed_on_and_previewed(db, capsys, cascade_service):
    before = _snapshot(db)
    _, plain = _run(db, capsys, "revoke", "--key-id", "key_old")
    _, preview = _run(db, capsys, "revoke", "--key-id", "key_old", "--cascade")
    assert (plain["cascade"], plain["would_revoke_key_ids"]) == (False, ["key_old"])
    assert (preview["cascade"], preview["would_revoke_key_ids"]) == (True, ["key_old", "key_soon"])
    assert _snapshot(db) == before
    _, done = _run(db, capsys, "revoke", "--key-id", "key_old", "--cascade", "--yes")
    assert (done["cascade"], done["revoked_key_ids"]) == (True, ["key_old", "key_soon"])
    assert [key_id for key_id, row in _keys(db).items() if row["revoked"]] == ["key_old", "key_soon", "key_gone", "key_gone_expired"]
    assert [call["cascade"] for call in cascade_service] == [False, True, True]
    assert {(call["key_id"], call["commit"], call["actor"]) for call in cascade_service} == {("key_old", False, cli.ACTOR)}


def test_a_refused_cascade_revokes_nothing(db, capsys, monkeypatch):
    async def refuse(session, *, actor, key_id, cascade=False, commit=True):
        await api_key_admin.revoke_api_key(session, actor=actor, key_id=key_id, commit=False)
        raise ApiKeyAdminError("cascade_too_large", 409, "More than 500 keys.")

    monkeypatch.setattr(cli, "revoke_api_key", refuse)
    for flags in ((), ("--yes",)):
        assert _refused(db, capsys, "revoke", "--key-id", "key_old", "--cascade", *flags) == "cascade_too_large"


# --- replace --------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("flags", [(), ("--revoke-old",)])
def test_replace_without_yes_only_previews(db, capsys, flags):
    before = _snapshot(db)
    code, payload = _run(db, capsys, "replace", "--key-id", "key_old", "--role", "tenant_admin", *flags)
    assert code == 0 and _snapshot(db) == before
    assert (payload["executed"], payload["revoke_old"]) == (False, bool(flags))
    assert payload["new_key"] == {"tenant_id": OWN, "name": "deploy-r2", "role": "tenant_admin", "expires_at": None}
    assert (payload["old_key"]["key_id"], payload["old_key"]["status"]) == ("key_old", "active")
    assert "--yes" in payload["notice"]
    assert set(payload) == {"action", "executed", "revoke_old", "new_key", "old_key", "notice"}


def test_the_preview_shows_the_default_expiry_of_a_platform_key(db, capsys):
    before = datetime.now(timezone.utc)
    _, payload = _run(db, capsys, "replace", "--key-id", "key_old", "--role", "admin")
    expires_at = _utc(datetime.fromisoformat(payload["new_key"]["expires_at"]))
    assert before + 30 * DAY <= expires_at <= datetime.now(timezone.utc) + 30 * DAY


def _replaced(factory, capsys, before: dict, *flags: str) -> tuple[dict, dict]:
    code, payload = _run(factory, capsys, "replace", "--key-id", "key_old", "--role", "tenant_admin", "--yes", *flags)
    assert (code, payload["executed"]) == (0, True)
    new_id = payload["api_key"]["key_id"]
    assert set(_keys(factory)) - {row["key_id"] for row in before["keys"]} == {new_id}
    new = _keys(factory)[new_id]
    assert (new["tenant_id"], new["name"], new["role"], new["status"], new["issued_by_key_id"]) == (
        OWN, "deploy-r2", "tenant_admin", "active", "cli")
    assert new["key_hash"] == auth.hash_api_key(payload["plaintext_key"])
    [created] = [row for row in _snapshot(factory)["events"] if row["event_type"] == "api_key.created"]
    assert (created["details"]["key_id"], created["details"]["replaces"]) == (new_id, "key_old")
    assert payload["api_key"]["replaces"] == "key_old"
    for row in _snapshot(factory)["events"]:
        assert payload["plaintext_key"] not in json.dumps([row["reason"], row["details"]])
    return payload, new


def test_replace_keeps_the_old_key_and_names_the_next_step(db, capsys):
    before = _snapshot(db)
    payload, new = _replaced(db, capsys, before)
    assert _snapshot(db)["keys"][: len(before["keys"])] == before["keys"]
    assert _events(db) == [("api_key.created", "cli", new["key_id"])]
    assert (payload["revoked_key_ids"], payload["old_key"]["status"]) == ([], "active")
    prefix = "python -m app.jobs.api_keys "
    assert payload["next_step"].startswith(prefix)
    code, done = _run(db, capsys, *payload["next_step"][len(prefix):].split())  # the printed command works as it is
    assert (code, done["revoked_key_ids"]) == (0, ["key_old"])
    assert _keys(db)["key_old"]["revoked"] is True and _keys(db)[new["key_id"]]["revoked"] is False


def test_replace_and_revoke_old_is_one_step(db, capsys):
    before = _snapshot(db)
    payload, new = _replaced(db, capsys, before, "--revoke-old")
    assert (payload["revoked_key_ids"], payload["old_key"]["status"], payload["next_step"]) == (["key_old"], "revoked", None)
    assert {key_id for key_id, row in _keys(db).items() if row["revoked"]} == {"key_old", "key_gone", "key_gone_expired"}
    assert sorted(_events(db)) == [("api_key.created", "cli", new["key_id"]), ("api_key.revoked", "cli", "key_old")]
    # The same command again creates no second key and revokes nothing again.
    assert _refused(db, capsys, "replace", "--key-id", "key_old", "--role", "tenant_admin", "--yes", "--revoke-old") == "api_key_not_active"


def test_the_audit_chain_covers_the_final_event(db, capsys):
    """``details.replaces`` is part of what the chain entry of the event protects."""
    _run(db, capsys, "replace", "--key-id", "key_old", "--role", "viewer", "--yes", "--revoke-old")

    async def verify(session):
        report = await audit_chain.verify(session, get_settings())
        return report["status"], report["issues"], report["checked_entries"]

    assert _work(db, verify) == ("ok", {}, 3)
    assert [row["entry_type"] for row in _snapshot(db)["chain"]] == ["genesis", "governance_event", "governance_event"]


@pytest.mark.parametrize("failing", ["api_key.revoked", "api_key.created"])
def test_a_failed_part_undoes_the_whole_replacement(db, capsys, failing):
    before = _snapshot(db)

    async def refuse(session):
        await session.execute(text(
            f"CREATE TRIGGER refuse_event BEFORE INSERT ON governance_events WHEN NEW.event_type = '{failing}' "
            "BEGIN SELECT RAISE(ABORT, 'event refused'); END"))
        await session.commit()

    _work(db, refuse)
    with pytest.raises(IntegrityError, match="event refused"):
        cli.main(["replace", "--key-id", "key_old", "--role", "viewer", "--yes", "--revoke-old"], session_factory=db)
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", "")
    assert _snapshot(db) == before


def test_a_key_revoked_in_the_meantime_is_not_replaced(db, capsys, monkeypatch):
    async def nothing_left(session, **_options):
        return RevokeResult(revoked_key_ids=())

    monkeypatch.setattr(cli, "revoke_api_key", nothing_left)
    assert _refused(db, capsys, "replace", "--key-id", "key_old", "--role", "viewer", "--yes", "--revoke-old") == "api_key_not_active"


@pytest.mark.parametrize(("key_id", "code"), [
    ("key_missing", "api_key_not_found"), ("key_gone", "api_key_not_active"), ("key_gone_expired", "api_key_not_active"),
    ("key_disabled", "api_key_not_active"), ("key_paused", "tenant_inactive"),
])
def test_what_replace_refuses(db, capsys, key_id, code):
    for flags in ((), ("--yes",), ("--revoke-old",), ("--yes", "--revoke-old")):
        assert _refused(db, capsys, "replace", "--key-id", key_id, "--role", "viewer", *flags) == code


def test_an_expired_key_can_be_replaced(db, capsys):
    code, payload = _run(db, capsys, "replace", "--key-id", "key_expired", "--role", "admin", "--yes", "--revoke-old")
    assert (code, payload["revoked_key_ids"]) == (0, ["key_expired"])
    assert _keys(db)[payload["api_key"]["key_id"]]["revoked"] is False


@pytest.mark.parametrize(("old", "new"), [
    ("deploy", "deploy-r2"), ("deploy-r2", "deploy-r3"), ("deploy-r9", "deploy-r10"), ("deploy-r", "deploy-r-r2"),
    ("部署", "部署-r2"), ("n" * 128, "n" * 125 + "-r2"), ("n" * 125 + "-r9", "n" * 124 + "-r10"),
])
def test_the_new_name_has_a_counting_suffix(old, new):
    assert cli.replacement_name(old) == new and len(new) <= cli.MAX_NAME_LENGTH


# --- list and audit-scope -------------------------------------------------------------------------------------------


def test_list_shows_expiry_issuer_and_an_expired_state(db, capsys):
    assert set(_listed(db, capsys)) == {"key_old", "key_soon", "key_paused"}
    rows = _listed(db, capsys, "--include-revoked")
    assert {key_id: row["status"] for key_id, row in rows.items()} == {
        "key_old": "active", "key_soon": "active", "key_paused": "active", "key_disabled": "disabled",
        "key_expired": "expired", "key_gone": "revoked", "key_gone_expired": "revoked"}
    stored = _keys(db)
    for key_id, row in rows.items():
        assert row["issued_by_key_id"] == stored[key_id]["issued_by_key_id"]
        shown = datetime.fromisoformat(row["expires_at"]) if row["expires_at"] else None
        assert _utc(shown) == _utc(stored[key_id]["expires_at"])
        assert row["replaces"] is None and "key_hash" not in row
    assert rows["key_soon"]["issued_by_key_id"] == "key_old"


def test_list_and_audit_scope_connect_the_new_key_with_the_old_one(db, capsys):
    _, first = _run(db, capsys, "replace", "--key-id", "key_old", "--role", "admin", "--yes")
    new_id = first["api_key"]["key_id"]
    assert _listed(db, capsys)[new_id]["replaces"] == "key_old"
    before = _snapshot(db)
    code, report = _run(db, capsys, "audit-scope")
    assert code == 0 and _snapshot(db) == before
    rows = {row["key_id"]: row for row in report["database_keys"]["keys"]}
    assert set(rows) == {"key_old", new_id}
    stored = _keys(db)
    assert {key_id: (row["issued_by_key_id"], row["replaces"]) for key_id, row in rows.items()} == {
        "key_old": (None, None), new_id: ("cli", "key_old")}
    assert rows["key_old"]["expires_at"] is None
    assert _utc(datetime.fromisoformat(rows[new_id]["expires_at"])) == _utc(stored[new_id]["expires_at"]) is not None
    assert first["plaintext_key"] not in json.dumps(report)


def test_every_command_names_the_replaced_key(db, capsys):
    first = _run(db, capsys, "replace", "--key-id", "key_old", "--role", "admin", "--yes")[1]["api_key"]["key_id"]
    revoke, replace = ("revoke", "--key-id", first), ("replace", "--key-id", first, "--role", "viewer")
    assert _listed(db, capsys)[first]["replaces"] == "key_old"
    assert _run(db, capsys, *revoke)[1]["api_key"]["replaces"] == "key_old"
    assert _run(db, capsys, *replace)[1]["old_key"]["replaces"] == "key_old"
    _, second = _run(db, capsys, *replace, "--yes")
    assert (second["old_key"]["replaces"], second["api_key"]["replaces"]) == ("key_old", first)
    assert _run(db, capsys, *revoke, "--yes")[1]["api_key"]["replaces"] == "key_old"
    assert _run(db, capsys, "revoke", "--key-id", "key_old")[1]["api_key"]["replaces"] is None


@pytest.mark.parametrize("details", [
    None, [], ["replaces"], "replaces", 7, {}, {"replaces": None}, {"replaces": ["key_gone"]}, {"replaces": {"key_id": "key_gone"}},
    {"replaces": 7}, {"key_id": 7, "replaces": 7}, {"key_id": ["key_old"], "replaces": ["key_gone"]},
], ids=repr)
def test_details_of_another_shape_name_no_replaced_key(db, capsys, details):
    """The event is the creation event of the key by its reason; its details are not what this version writes."""
    async def write(session):  # as a statement: the audit chain takes only an event whose details are an object
        await session.execute(insert(GovernanceEvent).values(
            tenant_id=OWN, user_id="key:legacy", event_type="api_key.created", decision="created",
            reason="API key key_old created.", details=details))
        await session.commit()

    _work(db, write)
    listed = _listed(db, capsys)["key_old"]
    assert listed["created_by"]["event_id"] is not None and listed["replaces"] is None
    _, report = _run(db, capsys, "audit-scope")
    assert [(row["key_id"], row["replaces"]) for row in report["database_keys"]["keys"]] == [("key_old", None)]
    command = ("replace", "--key-id", "key_old", "--role", "viewer")
    assert _run(db, capsys, *command)[1]["old_key"]["replaces"] is None
    code, done = _run(db, capsys, *command, "--yes", "--revoke-old")
    assert (code, done["old_key"]["replaces"], done["api_key"]["replaces"]) == (0, None, "key_old")
    assert _listed(db, capsys)[done["api_key"]["key_id"]]["replaces"] == "key_old"


# --- the plaintext and the output -----------------------------------------------------------------------------------

CREATE = ("create", "--tenant", OWN, "--role", "admin", "--name", "n")
REPLACE = ("replace", "--key-id", "key_old", "--role", "admin", "--yes")
ISSUING = pytest.mark.parametrize("command", [CREATE, REPLACE, (*REPLACE, "--revoke-old")], ids=["create", "replace", "revoke-old"])


class _Stdout:
    """A standard output whose ``write`` or ``flush`` fails, or that records what the database held at that moment."""

    def __init__(self, fail: str = "", error: Exception | None = None, on_write=None) -> None:
        self.fail, self.error, self.on_write, self.text = fail, error, on_write, ""

    def write(self, value: str) -> int:
        if self.on_write is not None:
            self.on_write()
        if self.fail == "write":
            raise self.error
        self.text += value
        return len(value)

    def flush(self) -> None:
        if self.fail == "flush":
            raise self.error


@pytest.fixture
def file_db(tmp_path):
    """A database file: a second connection sees only what is committed."""
    url = f"sqlite+aiosqlite:///{(tmp_path / 'keys.db').as_posix()}"

    async def prepare():
        engine = create_async_engine(url)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with async_sessionmaker(engine)() as session:
            session.add_all(_rows())
            await session.commit()
        await engine.dispose()

    asyncio.run(prepare())
    return tmp_path / "keys.db"


def _committed(path: Path) -> dict[str, tuple[str, int]]:
    import sqlite3

    connection = sqlite3.connect(path)
    try:
        return {row[0]: row[1:] for row in connection.execute("SELECT key_id, key_hash, revoked FROM tenant_api_keys")}
    finally:
        connection.close()


@ISSUING
def test_the_plaintext_is_printed_after_the_commit(file_db, monkeypatch, command):
    seen = []
    stdout = _Stdout(on_write=lambda: seen.append(_committed(file_db)))
    engine = create_async_engine(f"sqlite+aiosqlite:///{file_db.as_posix()}")
    monkeypatch.setattr(sys, "stdout", stdout)
    try:
        code = cli.main(list(command), session_factory=async_sessionmaker(engine, expire_on_commit=False))
    finally:
        monkeypatch.undo()
        asyncio.run(engine.dispose())
    payload = json.loads(stdout.text)
    assert code == 0 and seen
    key_hash, revoked = seen[0][payload["api_key"]["key_id"]]
    assert (key_hash, revoked) == (auth.hash_api_key(payload["plaintext_key"]), 0)
    assert seen[0]["key_old"][1] == int("--revoke-old" in command)


@ISSUING
@pytest.mark.parametrize("stdout", [
    _Stdout("write", BrokenPipeError(32, "Broken pipe")), _Stdout("flush", OSError(28, "No space left on device")),
    _Stdout("write", ValueError("I/O operation on closed file.")), None,
], ids=["broken pipe", "disk full", "closed file", "no stdout"])
def test_a_lost_output_names_the_key_on_stderr(db, capsys, monkeypatch, command, stdout):
    before = _keys(db)
    monkeypatch.setattr(sys, "stdout", stdout)
    code = cli.main(list(command), session_factory=db)
    monkeypatch.undo()
    err = capsys.readouterr().err
    [new_id] = set(_keys(db)) - set(before)
    message = json.loads(err)
    assert (code, message["action"], message["key_id"], message["error"]["code"]) == (OUTPUT_FAILED, command[0], new_id, "output_failed")
    assert "rg_" not in err and "plaintext_key" not in message
    assert _keys(db)["key_old"]["revoked"] is ("--revoke-old" in command)
    row = _listed(db, capsys)[new_id]
    assert row["replaces"] == (None if command is CREATE else "key_old")
    if "--revoke-old" in command:  # the same command again changes nothing; the new key is the one to replace
        assert _refused(db, capsys, *command) == "api_key_not_active"
        again = ["replace", "--key-id", new_id, "--role", "admin", "--yes", "--revoke-old"]
        assert _run(db, capsys, *again)[1]["revoked_key_ids"] == [new_id]


@pytest.mark.parametrize("command", [("list",), ("replace", "--key-id", "key_old", "--role", "viewer")])
def test_a_lost_output_without_a_new_key_names_none(db, capsys, monkeypatch, command):
    monkeypatch.setattr(sys, "stdout", None)
    code = cli.main(list(command), session_factory=db)
    monkeypatch.undo()
    message = json.loads(capsys.readouterr().err)
    assert (code, message["error"]["code"], message["key_id"]) == (OUTPUT_FAILED, "output_failed", None)


@pytest.mark.parametrize(("command", "code"), [
    (("replace", "--key-id", "key_paused", "--role", "viewer", "--yes"), "tenant_inactive"),
    (("create", "--tenant", OWN, "--role", "admin", "--name", "n", "--expires-in-days", "91"), "expires_too_far"),
    (("revoke", "--key-id", "key_missing", "--yes"), "api_key_not_found"),
])
def test_a_refusal_with_a_lost_output_keeps_its_code(db, capsys, monkeypatch, command, code):
    refusal = _run(db, capsys, *command)[1]["error"]["message"]
    before = _snapshot(db)
    monkeypatch.setattr(sys, "stdout", None)
    exit_code = cli.main(list(command), session_factory=db)
    monkeypatch.undo()
    message = json.loads(capsys.readouterr().err)
    assert (exit_code, message["action"], message["key_id"], message["error"]["code"]) == (2, command[0], None, code)
    assert message["error"]["message"].startswith(refusal) and "ran" not in message["error"]["message"].split()
    assert _snapshot(db) == before


def test_an_output_that_cannot_encode_a_name_still_gets_the_key(db, monkeypatch, tmp_path):
    _add(db, _key("key_named", name="部署"))
    target = tmp_path / "out.txt"
    with open(target, "w", encoding="ascii") as stdout:
        monkeypatch.setattr(sys, "stdout", stdout)
        code = cli.main(["replace", "--key-id", "key_named", "--role", "viewer", "--yes"], session_factory=db)
        monkeypatch.undo()
    payload = json.loads(target.read_text(encoding="ascii"))
    assert (code, payload["api_key"]["name"]) == (0, "部署-r2")
    assert _keys(db)[payload["api_key"]["key_id"]]["key_hash"] == auth.hash_api_key(payload["plaintext_key"])


def test_a_real_process_with_a_closed_pipe(file_db):
    """The exit code survives the interpreter's own flush at exit, and stderr is one line without the plaintext."""
    env = {**os.environ, "POSTGRES_DSN": f"sqlite+aiosqlite:///{file_db.as_posix()}", "APP_ENV": "test"}
    read_end, write_end = os.pipe()
    os.close(read_end)
    try:
        done = subprocess.run([sys.executable, "-m", "app.jobs.api_keys", *CREATE], cwd=ROOT, env=env, stdout=write_end,
                              stderr=subprocess.PIPE, text=True, timeout=120)
    finally:
        os.close(write_end)
    [new_id] = {key_id for key_id in _committed(file_db)} - {row.key_id for row in _rows() if isinstance(row, TenantApiKey)}
    assert done.returncode == OUTPUT_FAILED
    [line] = done.stderr.splitlines()
    assert json.loads(line)["key_id"] == new_id and "rg_" not in line


def test_nothing_logs_the_plaintext(db, capsys, caplog):
    caplog.set_level(logging.DEBUG)
    for command in (CREATE, (*REPLACE, "--revoke-old")):
        _, payload = _run(db, capsys, *command)
        assert payload["plaintext_key"] not in caplog.text


# --- arguments and help ---------------------------------------------------------------------------------------------


def _commands() -> dict[str, argparse.ArgumentParser]:
    [action] = [item for item in cli.build_parser()._actions if isinstance(item, argparse._SubParsersAction)]
    return dict(action.choices)


def test_no_command_takes_a_plaintext_key():
    commands = _commands()
    assert set(commands) == {"create", "list", "revoke", "replace", "audit-scope"}
    # Every argument by its ``dest``; a positional argument has no option string and would show as an empty list.
    arguments = {name: {item.dest: item.option_strings for item in parser._actions if item.dest != "help"}
                 for name, parser in commands.items()}
    assert arguments == {
        "create": {"tenant": ["--tenant"], "role": ["--role"], "name": ["--name"], "expires_in_days": ["--expires-in-days"]},
        "list": {"tenant": ["--tenant"], "created_by": ["--created-by"], "include_revoked": ["--include-revoked"]},
        "revoke": {"key_id": ["--key-id"], "cascade": ["--cascade"], "yes": ["--yes"]},
        "replace": {"key_id": ["--key-id"], "role": ["--role"], "expires_in_days": ["--expires-in-days"],
                    "revoke_old": ["--revoke-old"], "yes": ["--yes"]},
        "audit-scope": {},
    }
    assert {item.dest for item in cli.build_parser()._actions} == {"help", "command"}


@pytest.mark.parametrize("arguments", [
    ["revoke"], ["revoke", "--key", "key_old"], ["replace", "--key-id", "key_old"],
    ["replace", "--key-id", "key_old", "--role", "root"], ["replace", "--key-id", "key_old", "--role", "viewer", "--cascade"],
    ["create", "--tenant", OWN, "--role", "viewer", "--name", "n", "--expires-in-days", "1.5"],
])
def test_arguments_that_are_not_accepted(arguments, capsys):
    with pytest.raises(SystemExit) as caught:
        cli.build_parser().parse_args(arguments)
    assert caught.value.code == 2


def test_the_help_says_that_list_hides_expired_keys():
    for shown in (cli.__doc__, _commands()["list"].format_help()):
        assert "expired" in shown and "--include-revoked" in shown and "inactive tenant" in " ".join(shown.split())


# --- Postgres -------------------------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def migrated_dsn():
    with pg.scratch_database("rh_v166_key_cli") as dsn:
        # A separate process: an Alembic run disables the loggers of the process it runs in.
        subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=ROOT, check=True, capture_output=True,
                       env={**os.environ, "POSTGRES_DSN": dsn}, timeout=300)
        yield dsn


async def _wait_for_lock(engine) -> None:
    deadline = asyncio.get_running_loop().time() + 15
    waiting = text("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock'")
    async with engine.connect() as connection:
        # Within one transaction the server repeats the activity it returned first, so every look is its own transaction.
        connection = await connection.execution_options(isolation_level="AUTOCOMMIT")
        while not await connection.scalar(waiting):
            assert asyncio.get_running_loop().time() < deadline, "the second command never waited for the first"
            await asyncio.sleep(0.05)


@pytest.mark.postgres
@pytest.mark.parametrize("first_commits", [True, False], ids=["first commits", "first rolls back"])
def test_postgres_a_key_is_replaced_and_revoked_once(migrated_dsn, first_commits):
    """The replacement waits for a revocation in progress and then decides on what is committed."""
    tenant, old_id = f"t-{first_commits}".lower(), f"key_race_{first_commits}".lower()
    args = cli.build_parser().parse_args(["replace", "--key-id", old_id, "--role", "viewer", "--yes", "--revoke-old"])

    async def scenario():
        engine = create_async_engine(migrated_dsn)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with factory() as session:
                session.add_all([Tenant(tenant_id=tenant, display_name=tenant, status="active"), _key(old_id, tenant_id=tenant)])
                await session.commit()
            async with factory() as first:
                await api_key_admin.revoke_api_key(first, actor=cli.ACTOR, key_id=old_id, commit=False)
                second = asyncio.create_task(cli.run_command(args, factory))
                await _wait_for_lock(engine)
                await (first.commit() if first_commits else first.rollback())
            code, payload = await asyncio.wait_for(second, 15)
            async with factory() as session:
                keys = (await session.scalars(select(TenantApiKey).where(TenantApiKey.tenant_id == tenant))).all()
                events = (await session.scalars(select(GovernanceEvent).where(GovernanceEvent.tenant_id == tenant))).all()
                return (code, payload.get("error", {}).get("code"), sorted(key.revoked for key in keys),
                        sorted(event.event_type for event in events))
        finally:
            await engine.dispose()

    expected = {
        True: (2, "api_key_not_active", [True], ["api_key.revoked"]),
        False: (0, None, [False, True], ["api_key.created", "api_key.revoked"]),
    }
    assert pg.run_async(scenario) == expected[first_commits]


# --- Postgres: ``revoke --cascade`` and a child key issued at the same time -------------------------------------------


class _PausedCommit(AsyncSession):
    """The session of one CLI command, stopped just before its commit until ``go`` is set."""

    reached: asyncio.Event
    go: asyncio.Event

    async def commit(self) -> None:
        self.reached.set()
        await self.go.wait()
        await super().commit()


@pytest.mark.postgres
@pytest.mark.parametrize("child_first", [True, False], ids=["child first", "revocation first"])
def test_postgres_a_child_issued_during_a_cascade_is_revoked_or_refused(migrated_dsn, child_first):
    tenant, parent_id = f"t-cascade-{child_first}".lower(), f"key_parent_{child_first}".lower()
    args = cli.build_parser().parse_args(["revoke", "--key-id", parent_id, "--cascade", "--yes"])
    parent = ApiKeyActor.from_auth(AuthContext(enabled=True, tenant_id=tenant, role="tenant_admin", key_id=parent_id, source="db"))

    async def scenario():
        engine = create_async_engine(migrated_dsn)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        paused = async_sessionmaker(engine, expire_on_commit=False, class_=_PausedCommit)
        _PausedCommit.reached, _PausedCommit.go = asyncio.Event(), asyncio.Event()

        async def issue(session, commit):
            return await api_key_admin.issue_api_key(
                session, actor=parent, tenant_id=tenant, name="child", role="viewer", commit=commit)

        try:
            async with factory() as session:
                session.add_all([Tenant(tenant_id=tenant, display_name=tenant, status="active"),
                                 _key(parent_id, tenant_id=tenant, role="tenant_admin")])
                await session.commit()
            async with factory() as api:
                if child_first:
                    child = (await issue(api, commit=False)).record.key_id
                    command = asyncio.create_task(cli.run_command(args, factory))
                    await _wait_for_lock(engine)
                    await api.commit()
                    expected = [parent_id, child]
                else:
                    command = asyncio.create_task(cli.run_command(args, paused))
                    await asyncio.wait_for(_PausedCommit.reached.wait(), 15)
                    issuing = asyncio.create_task(issue(api, commit=True))
                    await _wait_for_lock(engine)
                    _PausedCommit.go.set()
                    with pytest.raises(ApiKeyAdminError) as refused:
                        await asyncio.wait_for(issuing, 15)
                    assert (refused.value.code, refused.value.status) == ("invalid_api_key", 401)
                    expected = [parent_id]
                code, payload = await asyncio.wait_for(command, 15)
            async with factory() as session:
                keys = (await session.scalars(select(TenantApiKey).where(TenantApiKey.tenant_id == tenant))).all()
                assert (code, payload["revoked_key_ids"]) == (0, expected)  # the named key first
                assert {key.key_id: key.revoked for key in keys} == dict.fromkeys(expected, True)
        finally:
            await engine.dispose()

    pg.run_async(scenario)
