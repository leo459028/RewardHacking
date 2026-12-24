"""Database API key CLI (v1.6.3 plan D9): ``python -m app.jobs.api_keys <command>``.

Outside ``APP_ENV=dev`` / ``test`` environment API keys (``API_KEYS``) are refused, so a deployment that only has the
API needs another way to get its first key; this is it, next to ``python -m app.jobs.users`` for the first admin.

Commands:
    create --tenant <id> --role <role> --name <name> [--expires-in-days <days>]
        Creates an active database API key. The plaintext key is printed **once**, in this command's output, after the
        commit; only its hash is stored. The ``api_key.created`` governance event (actor ``cli``) goes into the audit
        chain in the same transaction as the key. Without ``--expires-in-days`` a platform role gets the default expiry
        and other roles do not expire; the limits are those of the API (v1.6.6 D10).
    revoke --key-id <id> [--cascade] [--yes]
        Revokes a key (v1.6.6 D16); ``--cascade`` also revokes every key issued with it, directly or indirectly.
        Without ``--yes`` it only shows which keys would be revoked. A revoked key is left as it is.
    replace --key-id <id> --role <role> [--expires-in-days <days>] [--revoke-old] [--yes]
        Creates a key with the given role in the same tenant, named after the old one with a counting suffix
        (``-r2``, ``-r3``, ...); its event records the old key (``details.replaces``). The old key stays valid and the
        output names the command that revokes it. ``--revoke-old`` revokes it in the same transaction instead: both
        happen or neither does. The expiry follows the rules of ``create``; it is not copied from the old key. Without
        ``--yes`` it only shows what would be created.
    list [--tenant <id>] [--created-by env|key|user|cli|unknown] [--include-revoked]
        Lists keys with their creator (``app.services.api_key_provenance``). Revoked, disabled and expired keys are
        hidden unless ``--include-revoked``, which shows an expired key with status ``expired``. The keys of an
        inactive tenant are listed like any other, although the API refuses them (403) while the tenant is inactive.
        ``list --created-by env`` gives the same keys as the ``env_created_api_keys`` operations check.
    audit-scope
        Read-only (v1.6.5 D8): active database keys with a platform role (``admin``, ``super_admin``; they act on
        every tenant), ``API_KEYS`` entries with role ``admin`` or no role (position, tenant and role only, never the
        value), and governance events a database key wrote for another tenant. Writes nothing.

Output is one JSON object per line. Exit codes:
    0  success
    1  unexpected error (a traceback on stderr, for example when the database cannot be reached)
    2  refused, nothing was changed; the JSON carries the error code (on stderr if stdout cannot be written)
    3  the command ran but its output could not be written; stderr has one JSON object with the ``key_id`` of a new key.
       The plaintext of that key is lost, so replace it.

    docker compose exec -T api python -m app.jobs.api_keys create --tenant default --role admin --name first-admin-key
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import re
import sys
from typing import Any, Sequence, TextIO

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings, get_settings
from app.models.governance_event import GovernanceEvent
from app.models.tenant import Tenant, TenantApiKey
from app.services import api_key_provenance
from app.services.api_key_admin import KIND_CLI, ApiKeyActor, ApiKeyAdminError, issue_api_key, revoke_api_key
from app.services.auth import API_KEY_EXPIRED, API_KEY_ROLES, api_key_problem

CLI_ACTOR = api_key_provenance.CLI_ACTOR
ACTOR = ApiKeyActor(kind=KIND_CLI, role="admin", tenant_id=None, label=CLI_ACTOR, is_platform=True)
# v1.6.4 D10: the roles come from app.services.auth (the same list ``POST /v1/tenants/{tenant_id}/api-keys`` uses).
MAX_NAME_LENGTH = 128
EXIT_REFUSED = 2
EXIT_OUTPUT_FAILED = 3
PLAINTEXT_NOTICE = "The plaintext key is shown only once and is not stored; keep it in a secret manager now."
_NAME_SUFFIX = re.compile(r"(.*)-r([0-9]{1,9})", re.DOTALL)


class _Refused(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def key_view(
    key: TenantApiKey, creator: api_key_provenance.KeyCreator | None = None, replaces: str | None = None
) -> dict[str, Any]:
    """A key without its hash (and, of course, without the plaintext). ``replaces`` is the key it was issued for."""
    view: dict[str, Any] = {
        "key_id": key.key_id,
        "tenant_id": key.tenant_id,
        "name": key.name,
        "role": key.role,
        "status": "expired" if api_key_problem(key) == API_KEY_EXPIRED else key.status,  # v1.6.6 D16
        "key_prefix": key.key_prefix,
        "created_at": key.created_at.isoformat() if key.created_at else None,
        "revoked_at": key.revoked_at.isoformat() if key.revoked_at else None,
        "expires_at": key.expires_at.isoformat() if key.expires_at else None,
        "issued_by_key_id": key.issued_by_key_id,
        "replaces": replaces,
    }
    if creator is not None:
        view["created_by"] = creator.as_dict()
    return view


def replacement_name(name: str) -> str:
    """The old name with a counting suffix: ``deploy`` -> ``deploy-r2`` -> ``deploy-r3``; cut to the longest name."""
    match = _NAME_SUFFIX.fullmatch(name)
    base, number = (match.group(1), int(match.group(2)) + 1) if match else (name, 2)
    suffix = f"-r{number}"
    return base[: MAX_NAME_LENGTH - len(suffix)] + suffix


async def _replaced_keys(session: AsyncSession, keys: Sequence[TenantApiKey]) -> dict[str, str]:
    """``{new key_id: old key_id}`` for the keys that ``replace`` issued, from ``details.replaces`` of their event."""
    if not keys:
        return {}
    creators = await api_key_provenance.creators_for_keys(session, keys)
    stmt = select(GovernanceEvent.id, GovernanceEvent.details).where(
        GovernanceEvent.event_type == api_key_provenance.API_KEY_CREATED,
        GovernanceEvent.tenant_id.in_(sorted({key.tenant_id for key in keys})),
    )
    replaced = {
        event_id: details["replaces"]
        for event_id, details in await session.execute(stmt)
        if isinstance(details, dict) and isinstance(details.get("replaces"), str)
    }
    return {key_id: replaced[creator.event_id] for key_id, creator in creators.items() if creator.event_id in replaced}


async def _require_active_tenant(session: AsyncSession, tenant_id: str) -> None:
    tenant = await session.scalar(select(Tenant).where(Tenant.tenant_id == tenant_id))
    if tenant is None:
        raise _Refused("tenant_not_found", f"Tenant {tenant_id!r} does not exist.")
    if tenant.status != "active":
        raise _Refused("tenant_inactive", f"Tenant {tenant_id!r} is not active; its keys would be refused (403).")


async def _find_key(session: AsyncSession, key_id: str) -> TenantApiKey:
    key = await session.scalar(select(TenantApiKey).where(TenantApiKey.key_id == key_id))
    if key is None:
        raise _Refused("api_key_not_found", f"API key {key_id!r} does not exist.")
    return key


async def _create(session: AsyncSession, args: argparse.Namespace) -> dict[str, Any]:
    tenant_id = args.tenant.strip()
    name = args.name.strip()
    if not name or len(name) > MAX_NAME_LENGTH:
        raise _Refused("invalid_name", f"--name must be 1-{MAX_NAME_LENGTH} characters.")
    await _require_active_tenant(session, tenant_id)
    issued = await issue_api_key(
        session, actor=ACTOR, tenant_id=tenant_id, name=name, role=args.role, expires_in_days=args.expires_in_days, commit=False
    )
    key = issued.record
    creators = await api_key_provenance.creators_for_keys(session, [key])
    payload = {
        "action": "create",
        "api_key": key_view(key, creators[key.key_id]),
        "plaintext_key": issued.plaintext,
        "notice": PLAINTEXT_NOTICE,
    }
    await session.commit()  # last: whoever sees the plaintext has a key that exists
    return payload


async def _revoke(session: AsyncSession, args: argparse.Namespace) -> dict[str, Any]:
    """The preview is the revocation itself, rolled back: it names exactly the keys ``--yes`` revokes, or is refused
    for the same reason."""
    key = await _find_key(session, args.key_id.strip())
    replaces = (await _replaced_keys(session, [key])).get(key.key_id)
    before = key_view(key, replaces=replaces)
    result = await revoke_api_key(session, actor=ACTOR, key_id=key.key_id, cascade=args.cascade, commit=False)
    revoked = list(result.revoked_key_ids)
    payload: dict[str, Any] = {"action": "revoke", "executed": args.yes, "cascade": args.cascade}
    already = "the key and every key issued with it are already revoked" if args.cascade else "the key is already revoked"
    if not args.yes:
        await session.rollback()
        notice = "Preview: nothing was changed. Repeat the command with --yes to revoke."
        if not revoked:
            notice = f"Preview: {already}, there is nothing to revoke."
        return {**payload, "api_key": before, "would_revoke_key_ids": revoked, "notice": notice}
    payload.update(api_key=key_view(key, replaces=replaces), revoked_key_ids=revoked)
    if not revoked:
        payload["notice"] = f"Nothing was changed: {already}."
    await session.commit()
    return payload


async def _replace(session: AsyncSession, args: argparse.Namespace) -> dict[str, Any]:
    """One transaction for the new key, the old key and both events. As in ``_revoke`` the preview is rolled back; its
    key never exists, so neither its ID nor its plaintext is shown."""
    old = await _find_key(session, args.key_id.strip())
    not_active = _Refused("api_key_not_active", f"API key {old.key_id!r} is revoked or not active; create a new key instead.")
    if api_key_problem(old) not in (None, API_KEY_EXPIRED):
        raise not_active
    await _require_active_tenant(session, old.tenant_id)
    replaces = (await _replaced_keys(session, [old])).get(old.key_id)
    old_view = key_view(old, replaces=replaces)
    revoked: list[str] = []
    if args.revoke_old:  # first: it locks the old key, so only one of two replacements at the same time continues
        result = await revoke_api_key(session, actor=ACTOR, key_id=old.key_id, commit=False)
        revoked = list(result.revoked_key_ids)
        if not revoked:
            raise not_active
    issued = await issue_api_key(
        session,
        actor=ACTOR,
        tenant_id=old.tenant_id,
        name=replacement_name(old.name),
        role=args.role,
        expires_in_days=args.expires_in_days,
        commit=False,
    )
    new = issued.record
    payload: dict[str, Any] = {"action": "replace", "executed": args.yes, "revoke_old": args.revoke_old}
    if not args.yes:
        view = key_view(new)
        await session.rollback()
        return {
            **payload,
            "new_key": {name: view[name] for name in ("tenant_id", "name", "role", "expires_at")},
            "old_key": old_view,
            "notice": "Preview: nothing was changed. Repeat the command with --yes to create the new key.",
        }
    creator = (await api_key_provenance.creators_for_keys(session, [new]))[new.key_id]
    event = await session.get_one(GovernanceEvent, creator.event_id)
    event.details = {**event.details, "replaces": old.key_id}  # before the commit, which adds the event to the audit chain
    payload.update(
        api_key=key_view(new, creator, old.key_id),
        old_key=key_view(old, replaces=replaces),
        plaintext_key=issued.plaintext,
        revoked_key_ids=revoked,
        next_step=None if revoked else f"python -m app.jobs.api_keys revoke --key-id {old.key_id} --yes",
        notice=PLAINTEXT_NOTICE if revoked else f"{PLAINTEXT_NOTICE} The old key stays valid until you run next_step.",
    )
    await session.commit()
    return payload


async def _list(session: AsyncSession, args: argparse.Namespace) -> dict[str, Any]:
    rows = await api_key_provenance.list_keys_with_creators(
        session, tenant_id=args.tenant, created_by=args.created_by, active_only=not args.include_revoked
    )
    replaced = await _replaced_keys(session, [key for key, _ in rows])
    return {
        "action": "list",
        "filter": {"tenant": args.tenant, "created_by": args.created_by, "include_revoked": args.include_revoked},
        "count": len(rows),
        "api_keys": [key_view(key, creator, replaced.get(key.key_id)) for key, creator in rows],
    }


async def _audit_scope(session: AsyncSession, settings: Settings) -> dict[str, Any]:
    report = await api_key_provenance.audit_scope(
        session, env_api_keys=settings.api_keys or "", env_api_keys_allowed=settings.env_api_keys_allowed
    )
    listed = report["database_keys"]["keys"]
    stmt = select(TenantApiKey).where(TenantApiKey.key_id.in_([row["key_id"] for row in listed]))
    views = {key.key_id: key for key in (await session.scalars(stmt)).all()}
    replaced = await _replaced_keys(session, list(views.values()))
    for row in listed:  # v1.6.6 D16
        view = key_view(views[row["key_id"]], replaces=replaced.get(row["key_id"]))
        row.update({name: view[name] for name in ("expires_at", "issued_by_key_id", "replaces")})
    await session.rollback()  # read-only: never leave anything to commit
    return {"action": "audit-scope", **report}


async def run_command(
    args: argparse.Namespace,
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings | None = None,
) -> tuple[int, dict[str, Any]]:
    commands = {"create": _create, "revoke": _revoke, "replace": _replace, "list": _list}
    async with session_factory() as session:
        try:
            if args.command == "audit-scope":
                return 0, await _audit_scope(session, settings or get_settings())
            return 0, await commands[args.command](session, args)
        except (_Refused, ApiKeyAdminError) as exc:
            await session.rollback()
            return EXIT_REFUSED, {"action": args.command, "error": {"code": exc.code, "message": exc.message}}


def _add_expiry(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--expires-in-days", type=int, default=None, metavar="DAYS",
        help="lifetime in whole days; without it a platform role gets the default expiry and other roles do not expire",
    )


def _add_rotation_commands(sub: Any) -> None:
    """v1.6.6 D16: ``revoke`` and ``replace``. Both name a key by its ID; no command takes a plaintext key."""
    revoke = sub.add_parser("revoke", allow_abbrev=False, help="revoke an API key (a preview without --yes)")
    revoke.add_argument("--key-id", required=True)
    revoke.add_argument("--cascade", action="store_true", help="also revoke every key issued with it, directly or indirectly")
    revoke.add_argument("--yes", action="store_true", help="revoke; without it nothing is changed")
    replace = sub.add_parser("replace", allow_abbrev=False, help="issue a new key for an existing one (a preview without --yes)")
    replace.add_argument("--key-id", required=True, help="the key to replace")
    replace.add_argument("--role", required=True, choices=API_KEY_ROLES, help="role of the new key")
    _add_expiry(replace)
    replace.add_argument("--revoke-old", action="store_true", help="revoke the old key in the same transaction (not the keys it issued)")
    replace.add_argument("--yes", action="store_true", help="create the key (plaintext printed once); without it nothing is changed")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.jobs.api_keys", description=__doc__.splitlines()[0], allow_abbrev=False)
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("create", allow_abbrev=False, help="create a database API key (plaintext printed once)")
    create.add_argument("--tenant", required=True)
    create.add_argument("--role", required=True, choices=API_KEY_ROLES)
    create.add_argument("--name", required=True)
    _add_expiry(create)
    _add_rotation_commands(sub)
    listing_help = (
        "list API keys with their creator, also those of an inactive tenant; "
        "revoked, disabled and expired keys only with --include-revoked"
    )
    listing = sub.add_parser("list", allow_abbrev=False, help=listing_help, description=listing_help)
    listing.add_argument("--tenant", default=None)
    listing.add_argument("--created-by", default=None, choices=api_key_provenance.CREATOR_KINDS)
    listing.add_argument("--include-revoked", action="store_true", help="also list revoked, expired and disabled keys")
    sub.add_parser("audit-scope", allow_abbrev=False, help="read-only: list keys that act on every tenant (v1.6.5 D8)")
    return parser


def _write_line(stream: TextIO | None, payload: dict[str, Any]) -> None:
    if stream is None:  # the process was started with this output closed
        raise OSError("the output is closed")
    try:
        stream.write(json.dumps(payload, sort_keys=True, ensure_ascii=False) + "\n")
    except UnicodeEncodeError:  # nothing was written; the same JSON without characters this output does not have
        stream.write(json.dumps(payload, sort_keys=True) + "\n")
    stream.flush()


def _output_failed(payload: dict[str, Any]) -> int:
    """The output is lost: say on stderr what happened. A refusal keeps its code; a new key is named, never its plaintext."""
    with contextlib.suppress(OSError, ValueError, AttributeError):
        # The interpreter flushes stdout once more at exit; that must not fail again or change the exit code.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    issued = payload["api_key"]["key_id"] if "plaintext_key" in payload else None
    if refusal := payload.get("error"):
        code, message = refusal["code"], f"{refusal['message']} (Standard output could not be written.)"
    else:
        code, message = "output_failed", "The command ran, but its output could not be written."
    if issued:
        message += " The new key exists and its plaintext is lost: replace or revoke it."
    with contextlib.suppress(OSError, ValueError):
        _write_line(sys.stderr, {"action": payload["action"], "key_id": issued, "error": {"code": code, "message": message}})
    return EXIT_REFUSED if refusal else EXIT_OUTPUT_FAILED


def main(
    argv: Sequence[str] | None = None,
    *,
    settings: Settings | None = None,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> int:
    args = build_parser().parse_args(argv)
    settings = settings or get_settings()

    async def _run() -> tuple[int, dict[str, Any]]:
        if session_factory is not None:
            return await run_command(args, session_factory, settings)
        from app.infra import postgres

        postgres.init_engine(settings)
        try:
            return await run_command(args, postgres.SessionLocal, settings)
        finally:
            await postgres.close_engine()

    code, payload = asyncio.run(_run())
    try:
        _write_line(sys.stdout, payload)
    except (OSError, ValueError):
        return _output_failed(payload)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
