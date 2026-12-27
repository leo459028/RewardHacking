"""v1.6.4 D6: helpers for tests that need a real Postgres (``@pytest.mark.postgres``).

Locks, uniqueness, column precision and ``alembic check`` only show their real behaviour on Postgres; the rest of the
suite runs on SQLite with ``create_all``. These tests read ``RH_TEST_POSTGRES_DSN`` (an asyncpg DSN whose user may
create databases, for example ``postgresql+asyncpg://app:app@localhost:5432/postgres``) and never ``POSTGRES_DSN``, so
the other tests keep their settings. Each test module works in a scratch database of its own, created and dropped
here; the database named in the DSN is never written to.

Without ``RH_TEST_POSTGRES_DSN`` these tests are skipped. CI also sets ``RH_REQUIRE_POSTGRES_TESTS=1``, which turns a
missing DSN or any skipped Postgres test into a failure (``tests/conftest.py``), so the step cannot pass silently.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy.engine import make_url

DSN_ENV = "RH_TEST_POSTGRES_DSN"
REQUIRE_ENV = "RH_REQUIRE_POSTGRES_TESTS"
# What SQLAlchemy calls the lock timeout of Postgres (55P03) through asyncpg: 2.0, then 2.1.
LOCK_TIMEOUT_ERRORS = frozenset({"DBAPIError", "OperationalError"})


def postgres_dsn() -> str:
    return os.environ.get(DSN_ENV, "").strip()


def postgres_required() -> bool:
    return os.environ.get(REQUIRE_ENV, "").strip().lower() in {"1", "true", "yes"}


def _in_thread(function: Callable[[], Any]) -> Any:
    """Run ``function`` in a fresh thread, so callers work inside and outside a running event loop."""
    result: dict[str, Any] = {}

    def target() -> None:
        try:
            result["value"] = function()
        except BaseException as exc:  # re-raised in the caller's thread
            result["error"] = exc

    thread = threading.Thread(target=target)
    thread.start()
    thread.join()
    if "error" in result:
        raise result["error"]
    return result.get("value")


def run_async(coro_factory: Callable[[], Any]) -> Any:
    return _in_thread(lambda: asyncio.run(coro_factory()))


async def _admin_execute(dsn: str, statement: str) -> None:
    import asyncpg

    url = make_url(dsn)
    connection = await asyncpg.connect(
        user=url.username, password=url.password, host=url.host, port=url.port or 5432, database=url.database or "postgres"
    )
    try:
        await connection.execute(statement)
    finally:
        await connection.close()


@contextmanager
def scratch_database(prefix: str = "rh_test") -> Iterator[str]:
    """Create an empty database next to the one in ``RH_TEST_POSTGRES_DSN`` and yield its asyncpg DSN."""
    base = postgres_dsn()
    name = f"{prefix}_{uuid.uuid4().hex[:12]}"
    try:  # the create too: an interrupt during it must not leave the database behind
        run_async(lambda: _admin_execute(base, f'CREATE DATABASE "{name}"'))
        yield make_url(base).set(database=name).render_as_string(hide_password=False)
    finally:
        run_async(lambda: _admin_execute(base, f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))


@contextmanager
def _settings_dsn(dsn: str) -> Iterator[None]:
    """``migrations/env.py`` reads ``POSTGRES_DSN`` through ``get_settings()``; point it at ``dsn`` for one command."""
    from app.core.config import get_settings

    previous = os.environ.get("POSTGRES_DSN")
    os.environ["POSTGRES_DSN"] = dsn
    get_settings.cache_clear()
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("POSTGRES_DSN", None)
        else:
            os.environ["POSTGRES_DSN"] = previous
        get_settings.cache_clear()


@contextmanager
def logging_unchanged() -> Iterator[None]:
    """Alembic's ``env.py`` configures logging for its own process and disables every existing logger; undo that here,
    or later tests that read the log find nothing."""
    known = [logging.getLogger(), *(item for item in logging.Logger.manager.loggerDict.values() if isinstance(item, logging.Logger))]
    before = [(logger, logger.disabled, logger.level, logger.propagate, logger.handlers[:]) for logger in known]
    try:
        yield
    finally:
        for logger, disabled, level, propagate, handlers in before:
            logger.disabled, logger.propagate, logger.handlers[:] = disabled, propagate, handlers
            logger.setLevel(level)


def alembic(dsn: str, command_name: str, *args: Any) -> Any:
    """Run an Alembic command (``upgrade``, ``downgrade``, ``check``, ``current``) against ``dsn``.

    ``env.py`` calls ``asyncio.run``, so the command runs in its own thread.
    """
    from alembic import command
    from alembic.config import Config

    config = Config("alembic.ini")

    def call() -> Any:
        with logging_unchanged(), _settings_dsn(dsn):
            return getattr(command, command_name)(config, *args)

    return _in_thread(call)


async def scalar(dsn: str, statement: str, *params: Any) -> Any:
    import asyncpg

    url = make_url(dsn)
    connection = await asyncpg.connect(
        user=url.username, password=url.password, host=url.host, port=url.port or 5432, database=url.database
    )
    try:
        return await connection.fetchval(statement, *params)
    finally:
        await connection.close()


async def execute(dsn: str, statement: str, *params: Any) -> None:
    import asyncpg

    url = make_url(dsn)
    connection = await asyncpg.connect(
        user=url.username, password=url.password, host=url.host, port=url.port or 5432, database=url.database
    )
    try:
        await connection.execute(statement, *params)
    finally:
        await connection.close()
