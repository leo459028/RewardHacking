"""v1.6.4 P2: deprecated Dashboard variables (D14), Operations notices for per-process secrets, the example database
password and an unset APP_ENV (D15), and one production rule plus capped key lists (D16).

D13 (governance events name their actor) is checked for the whole suite by ``tests/conftest.py``; its own tests are
at the end of this file."""

from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path

import pytest

from app.core.config import Settings, get_settings
from app.services import operations, startup_guard
from tests import test_v163_key_provenance as v163

ROOT = Path(__file__).resolve().parents[1]
SECRET = "s3cr3t-v164-not-real"


def _settings(**values) -> Settings:
    return Settings(_env_file=None, **values)


# --- D14 ------------------------------------------------------------------------------------------------------------


def test_deprecated_dashboard_credentials_default_to_unset():
    settings = _settings()
    assert (settings.dashboard_username, settings.dashboard_password) == (None, None)
    assert settings.dashboard_legacy_credentials_set is False


@pytest.mark.parametrize("values", [{"dashboard_username": "admin", "dashboard_password": "admin"},
                                    {"dashboard_password": "admin"}, {"dashboard_username": "ops"}])
def test_any_deprecated_dashboard_credential_counts_as_set(values):
    """admin / admin used to look like the default, so a deployment that still set them was never warned."""
    assert _settings(**values).dashboard_legacy_credentials_set is True


def test_no_default_password_literal_in_settings():
    source = (ROOT / "app" / "core" / "config.py").read_text(encoding="utf-8")
    assert not re.search(r"dashboard_password:[^\n]*=\s*[\"']", source)


# --- D15 ------------------------------------------------------------------------------------------------------------


def test_csrf_secret_warns_only_in_production_with_session_sign_in():
    assert operations._dashboard_csrf_secret_check(_settings(app_env="prod", dashboard_auth_mode="session")).status == "warn"
    for values in ({"app_env": "dev"}, {"app_env": "prod", "dashboard_csrf_secret": SECRET}):
        check = operations._dashboard_csrf_secret_check(_settings(dashboard_auth_mode="session", **values))
        assert check.status == "pass" and SECRET not in repr(check)
    staging = _settings(app_env="staging", dashboard_auth_mode="session")
    assert operations._dashboard_csrf_secret_check(staging).metadata == {"configured": False, "applies": True}


@pytest.mark.parametrize("app_env", ["dev", "prod"])
def test_sampled_rerun_secret_warns_in_every_environment(app_env):
    check = operations._sandbox_verify_sample_secret_check(_settings(app_env=app_env, sandbox_verify_mode="sampled"))
    assert check.status == "warn" and check.metadata == {"mode": "sampled", "configured": False}
    for values in ({"sandbox_verify_mode": "off"}, {"sandbox_verify_mode": "all"},
                   {"sandbox_verify_mode": "sampled", "sandbox_verify_sample_secret": SECRET}):
        check = operations._sandbox_verify_sample_secret_check(_settings(app_env=app_env, **values))
        assert check.status == "pass" and SECRET not in repr(check)


def test_example_database_password_warns_in_production_without_revealing_the_dsn():
    check = operations._default_database_password_check(_settings(app_env="prod"))
    assert check.status == "warn" and check.metadata == {"default_password": True, "applies": True}
    assert "app:app" not in repr(check) and "localhost" not in repr(check) and "postgresql" not in check.detail
    assert operations._default_database_password_check(_settings(app_env="dev")).status == "pass"
    own = operations._default_database_password_check(
        _settings(app_env="prod", postgres_dsn=f"postgresql+asyncpg://app:{SECRET}@db:5432/app"))
    assert own.status == "pass" and own.metadata["default_password"] is False and SECRET not in repr(own)
    assert operations._uses_default_database_password("not a dsn") is False


def test_new_checks_appear_on_the_operations_readiness(client):
    body = client.get("/v1/operations/readiness").json()
    keys = {item["check_key"]: item["status"] for item in body["checks"]}
    for key in ("dashboard_csrf_secret", "sandbox_verify_sample_secret", "default_database_password"):
        assert keys[key] == "pass", (key, keys[key])  # the test stack is APP_ENV=dev, sampling off


def test_unset_app_env_logs_one_line(caplog):
    with caplog.at_level(logging.INFO, logger="app.services.startup_guard"):
        message = startup_guard.report_app_env_source(_settings())
    assert "APP_ENV is not set" in message and message in caplog.text
    assert startup_guard.report_app_env_source(_settings(app_env="dev")) == ""


# --- D16 ------------------------------------------------------------------------------------------------------------


def test_only_settings_decides_what_production_is():
    """v1.6.3 centralised the rule in Settings.is_production_like; docker_config still had its own copy."""
    offenders = [
        path.relative_to(ROOT).as_posix()
        for path in (ROOT / "app").rglob("*.py")
        if path != ROOT / "app" / "core" / "config.py" and "DEVELOPMENT_APP_ENVS" in path.read_text(encoding="utf-8")
    ]
    assert offenders == []
    source = (ROOT / "app" / "services" / "sandbox" / "docker_config.py").read_text(encoding="utf-8")
    assert "is_production_like" in source and "app_env" not in source


def test_operations_lists_at_most_50_key_ids_but_counts_them_all(session_factory):
    ids = [f"key_env{n:03d}" for n in range(55)]
    v163._seed(session_factory, keys=[v163._key(key_id) for key_id in ids],
               events=[v163._api_event_v163(key_id, "legacy") for key_id in ids])
    check = v163._env_check(session_factory)
    assert check.metadata["count"] == 55 and check.metadata["truncated"] is True
    assert check.metadata["key_ids"] == sorted(ids)[:50]
    small = [f"key_few{n}" for n in range(3)]
    assert operations._capped(small) == small and operations.KEY_IDS_IN_METADATA == 50


# --- D13 ------------------------------------------------------------------------------------------------------------

GOVERNANCE_WRITERS = ("GovernanceEvent", "persist_governance_event", "add_governance_event")


def _writers_without_user_id() -> list[str]:
    import ast

    found = []
    for path in sorted((ROOT / "app").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
            keywords = {keyword.arg for keyword in node.keywords}
            if name in GOVERNANCE_WRITERS and "user_id" not in keywords and None not in keywords:
                found.append(f"{path.relative_to(ROOT).as_posix()}:{node.lineno}")
    return found


def test_every_governance_event_writer_names_an_actor():
    """A writer that leaves user_id out records a blank actor; the API tenant / key writers did up to v1.6.3."""
    assert _writers_without_user_id() == []


def _write_event(session_factory, user_id: str) -> None:
    import asyncio

    from app.models.governance_event import GovernanceEvent

    async def write():
        async with session_factory() as session:
            session.add(GovernanceEvent(tenant_id="default", user_id=user_id, event_type="test.actor", decision="ok"))
            await session.commit()

    asyncio.run(write())


@pytest.mark.parametrize(("auth", "user_id", "recorded"), [
    ("true", "", True), ("true", "   ", True), ("true", "system", False), ("false", "", False),
])
def test_conftest_records_blank_actors_only_with_authentication_on(session_factory, monkeypatch, auth, user_id, recorded):
    from app.core.config import get_settings
    from tests import conftest

    monkeypatch.setenv("AUTH_ENABLED", auth)
    monkeypatch.setenv("APP_ENV", "test")
    get_settings.cache_clear()
    try:
        _write_event(session_factory, user_id)
        assert ("test.actor" in conftest._blank_actor_events) is recorded
    finally:
        conftest._blank_actor_events.clear()  # this test's blank event is deliberate
        get_settings.cache_clear()


def test_blank_actor_allowlist_stays_empty():
    """D13: every existing writer was fixed in v1.6.4, so no event type is exempt. Add one only with a reason."""
    from tests import conftest

    assert conftest.BLANK_ACTOR_ALLOWLIST == frozenset()


def test_policy_events_name_the_authenticated_key_not_the_claimed_updated_by(client, session_factory, monkeypatch):
    """Code review finding 1 (2026-12-05): ``updated_by`` is a display field the client fills in; the governance events
    of a policy change name the key that made it, so a tenant_admin key cannot record someone else as the actor."""
    from sqlalchemy import select

    from app.models.governance_event import GovernanceEvent

    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("API_KEYS", "ta-key-v164:actor-tenant:tenant_admin")
    get_settings.cache_clear()
    response = client.put(
        "/v1/tenants/actor-tenant/evaluation-policy",
        headers={"X-API-Key": "ta-key-v164"},
        json={"protected_paths": ["grader/**"], "updated_by": "user:alice", "allow_external_judge": True, "external_judge_profiles": []},
    )
    assert response.status_code == 200, response.text
    assert response.json()["updated_by"] == "user:alice"  # the display field keeps the client's text

    async def _events():
        async with session_factory() as session:
            rows = await session.scalars(select(GovernanceEvent).where(GovernanceEvent.tenant_id == "actor-tenant"))
            return {row.event_type: row.user_id for row in rows}

    events = asyncio.run(_events())
    assert set(events) == {"evaluation.policy.updated", "evaluation.external_judge_consent.updated"}
    for event_type, actor in events.items():
        assert actor.startswith("key:") and actor != "user:alice", (event_type, actor)
