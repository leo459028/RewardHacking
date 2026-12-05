"""v1.6.4 D17 / D18: scripts/fresh_deploy_check.py. The Docker runs happen in the release gate and in CI; these tests
cover the static checks, how results are judged and what the script is allowed to touch."""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts import fresh_deploy_check as fdc

ROOT = Path(__file__).resolve().parents[1]

EXAMPLE = (ROOT / "deploy" / "docker-compose.release.example.yml").read_text(encoding="utf-8")
VERSION = fdc.project_version((ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def test_compose_example_defaults_to_this_release():
    """The check deploys the example unchanged, so its default image must be the version being released."""
    assert fdc.compose_default_problem(EXAMPLE, VERSION) is None
    assert fdc.compose_default_image(EXAMPLE) == f"ghcr.io/leo459028/rewardhacking:v{VERSION}"


def test_a_stale_compose_default_is_reported():
    stale = EXAMPLE.replace(f":v{VERSION}}}", ":v1.0.0}")
    assert "expected ghcr.io/leo459028/rewardhacking" in fdc.compose_default_problem(stale, VERSION)
    assert "no ${RH_IMAGE" in fdc.compose_default_problem("services: {}", VERSION)


def test_the_copy_publishes_no_port_and_changes_nothing_else():
    copy = fdc.without_published_port(EXAMPLE)
    assert "8000:8000" not in copy
    assert EXAMPLE.replace(fdc.PUBLISHED_PORT_BLOCK, "") == copy
    with pytest.raises(ValueError):
        fdc.without_published_port(copy)


@pytest.mark.parametrize(("code", "output", "refused"), [
    (3, "ERROR startup refused: AUTH_ENABLED=false", True),
    (0, "startup refused: printed but the process exited 0", False),
    (1, "ModuleNotFoundError: app", False),
    (124, "timed out after 120s", False),
])
def test_only_a_non_zero_exit_with_the_marker_counts_as_refused(code, output, refused):
    assert fdc.is_refusal(code, output) is refused


def test_refusal_runs_need_no_database_and_keep_the_image_app_env():
    for _case, env in fdc.REFUSAL_CASES:
        cmd = fdc.refusal_command("img:1", env)
        assert cmd[:6] == ["docker", "run", "--rm", "--network", "none", "-e"] and "RH_AUTO_MIGRATE=false" in cmd
        assert cmd[-1] == "img:1" and not any(part.startswith("APP_ENV=") for part in cmd)
    assert {case for case, _ in fdc.REFUSAL_CASES} == {"c1_auth_disabled_refused", "c3_dashboard_off_refused"}


def test_env_key_must_look_exactly_like_a_wrong_key():
    wrong = {"status": 401, "body": '{"error":{"code":"invalid_api_key"}}'}
    assert fdc.judge_env_key(dict(wrong), wrong) is None
    assert "differently" in fdc.judge_env_key({"status": 401, "body": '{"error":{"code":"env_key_refused"}}'}, wrong)
    assert "got 200" in fdc.judge_env_key({"status": 200, "body": "[]"}, wrong)


@pytest.mark.parametrize(("probe", "ok"), [
    ({"status": 303, "location": "/dashboard/login?next=/dashboard"}, True),
    ({"status": 307, "location": "http://127.0.0.1:8000/dashboard/login"}, True),
    ({"status": 200, "location": ""}, False),
    ({"status": 303, "location": "/elsewhere"}, False),
    ({"status": None, "location": ""}, False),
])
def test_dashboard_must_redirect_to_sign_in(probe, ok):
    assert (fdc.judge_dashboard(probe) is None) is ok


def test_probe_never_follows_redirects_and_sends_the_key_only_when_given():
    script = fdc.probe_script("/dashboard")
    compile(script, "probe", "exec")
    assert "redirect_request" in script and "X-API-Key" not in script
    assert "'X-API-Key': 'k1'" in fdc.probe_script("/v1/runs", "k1")


def test_env_file_leaves_app_env_to_the_image():
    text = fdc.env_file_text("pw", "env-abc")
    assert "APP_ENV" not in text and "API_KEYS=env-abc:default:admin" in text and "POSTGRES_PASSWORD=pw" in text


def test_compose_commands_only_drive_projects_the_script_created(tmp_path):
    cmd = fdc.compose_command("rhfresh0a1b2c3d", tmp_path / "c.yml", "down", "-v")
    assert cmd[:4] == ["docker", "compose", "-p", "rhfresh0a1b2c3d"] and cmd[-2:] == ["down", "-v"]
    with pytest.raises(ValueError):
        fdc.compose_command("rewardhacking", tmp_path / "c.yml", "down", "-v")


def test_release_gate_runs_the_full_check_after_the_migrations():
    from scripts import release_gate as gate

    keys = [step.key for step in gate.STEPS]
    step = next(step for step in gate.STEPS if step.key == "fresh_deploy")
    assert step.group == "docker" and "scripts/fresh_deploy_check.py" in step.cmd and "--refusal-only" not in step.cmd
    assert keys.index("alembic_check") < keys.index("fresh_deploy") < keys.index("browser_e2e")
    assert gate.extract_facts(step, "PASS a\nfresh deploy check: 9/9 passed\n") == {"passed": "9", "total": "9"}


def test_ci_image_job_checks_the_startup_refusals():
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    image_job = ci[ci.index("\n  image:"):ci.index("\n  dependencies:")]
    assert "python scripts/fresh_deploy_check.py --refusal-only --image rewardhacking:ci" in image_job
    assert image_job.index("Build image (not pushed)") < image_job.index("fresh_deploy_check.py")


@pytest.mark.parametrize("failing_step", ["tag", "up"])
def test_keep_on_failure_keeps_the_stack_when_tagging_or_start_up_fails(monkeypatch, failing_step):
    """Code review finding 6: an early failure must reach ``finally``, so --keep-on-failure skips the clean-up."""
    calls: list[list[str]] = []
    ids = {"rewardhacking-api:latest": "sha256:candidate"}

    def fake_run(cmd, timeout=300, cwd=None):
        calls.append(cmd)
        if cmd[:2] == ["docker", "tag"] and failing_step != "tag":
            ids[cmd[3]] = cmd[2]
        if "up" in cmd and failing_step == "up":
            return 1, "boom"
        return 0, ""

    monkeypatch.setattr(fdc, "_run", fake_run)
    monkeypatch.setattr(fdc, "image_id", lambda name: ids.get(name))
    outcomes = fdc.full_check("rewardhacking-api:latest", keep_on_failure=True)
    assert outcomes[-1].ok is False and outcomes[-1].case == ("candidate_tagged" if failing_step == "tag" else "stack_started")
    assert not [cmd for cmd in calls if "down" in cmd], "the stack was removed although --keep-on-failure was given"


def test_doc_header_check_names_the_baseline_as_a_tag():
    """Code review finding 5: release branches share the tag's name, so the diff must not take the branch."""
    source = (Path(__file__).resolve().parents[1] / "scripts" / "doc_header_check.py").read_text(encoding="utf-8")
    assert 'f"refs/tags/{baseline}"' in source


def test_release_gate_waits_for_healthy_services_before_migrating():
    """Code review finding 2: the gate's alembic upgrade raced the API's own start-up migration on an empty database."""
    from scripts import release_gate as gate

    build = next(step for step in gate.STEPS if step.key == "docker_build")
    assert "--wait" in build.cmd and build.cmd.index("--wait") > build.cmd.index("up")
