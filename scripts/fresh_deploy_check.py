"""Fresh deployment check for a candidate image (v1.6.4 D17 / D18).

Usage:
    python scripts/fresh_deploy_check.py --image rewardhacking-api:latest   # full check (release gate)
    python scripts/fresh_deploy_check.py --refusal-only --image rewardhacking:ci   # CI image job, no database

The full check deploys the candidate the way docs/deployment.md tells a new operator to, from
deploy/docker-compose.release.example.yml, and checks what v1.6.3 fixed:

  (a)  the old development key ``demo-key`` gets 401;
  (b)  a key in API_KEYS gets 401 outside dev / test, with the same body as a wrong key;
  (c1) AUTH_ENABLED=false refuses to start (``startup refused:``) under the image's own APP_ENV;
  (c2) the Dashboard redirects to its sign-in page;
  (c3) DASHBOARD_AUTH_MODE=off refuses to start;
  (d)  the first key created with the documented CLI command works.

The compose example is never edited and RH_IMAGE is not overridden: the script first checks that the example's
default image is ``ghcr.io/leo459028/rewardhacking:v<pyproject version>``, tags the candidate with that name locally,
confirms the tag points at the candidate, starts it with ``--pull missing`` (the tagged candidate is present, so it is
never pulled; Postgres, Redis and Kafka are pulled when absent) and restores the tag afterwards. It runs in its own
compose project with no published port (the copy drops the API's ``8000:8000`` line), next to the development stack,
and removes only that project.
``--refusal-only`` runs (c1) and (c3) alone; they need no database (``RH_AUTO_MIGRATE=false``, ``--network none``).
"""

from __future__ import annotations

import argparse
import json
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "deploy" / "docker-compose.release.example.yml"
PUBLISHED_REPOSITORY = "ghcr.io/leo459028/rewardhacking"
REFUSAL_MARKER = "startup refused:"
PROJECT_PREFIX = "rhfresh"
PUBLISHED_PORT_BLOCK = '    ports:\n      - "8000:8000"\n'
# (c1) and (c3): each must stop the API before it serves anything. APP_ENV is left to the image (ENV APP_ENV=prod).
REFUSAL_CASES: tuple[tuple[str, dict[str, str]], ...] = (
    ("c1_auth_disabled_refused", {"AUTH_ENABLED": "false"}),
    ("c3_dashboard_off_refused", {"DASHBOARD_AUTH_MODE": "off"}),
)


@dataclass
class Outcome:
    case: str
    ok: bool
    detail: str


# --- pure helpers (unit-tested in tests/test_v164_fresh_deploy.py) ---------------------------------------------------


def project_version(pyproject: str) -> str:
    match = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.M)
    if not match:
        raise ValueError("pyproject.toml has no version")
    return match.group(1)


def compose_default_image(compose_text: str) -> str:
    match = re.search(r"\$\{RH_IMAGE:-([^}]+)\}", compose_text)
    if not match:
        raise ValueError("the compose example has no ${RH_IMAGE:-...} default")
    return match.group(1)


def expected_image(version: str) -> str:
    return f"{PUBLISHED_REPOSITORY}:v{version}"


def compose_default_problem(compose_text: str, version: str) -> str | None:
    """None when the example's default image is this release; otherwise what is wrong."""
    try:
        found = compose_default_image(compose_text)
    except ValueError as exc:
        return str(exc)
    want = expected_image(version)
    return None if found == want else f"compose example defaults to {found}, expected {want}"


def without_published_port(compose_text: str) -> str:
    if compose_text.count(PUBLISHED_PORT_BLOCK) != 1:
        raise ValueError("expected exactly one published API port (8000:8000) in the compose example")
    return compose_text.replace(PUBLISHED_PORT_BLOCK, "")


def is_refusal(code: int, output: str) -> bool:
    return code != 0 and REFUSAL_MARKER in output


def judge_env_key(env_key: dict, wrong_key: dict) -> str | None:
    if env_key.get("status") != 401:
        return f"an API_KEYS key got {env_key.get('status')} (expected 401)"
    if env_key.get("body") != wrong_key.get("body") or wrong_key.get("status") != 401:
        return "an API_KEYS key is answered differently from a wrong key"
    return None


def judge_dashboard(probe: dict) -> str | None:
    status, location = probe.get("status"), str(probe.get("location") or "")
    if status in (302, 303, 307) and "/dashboard/login" in location:
        return None
    return f"/dashboard answered {status} (location {location!r}); expected a redirect to /dashboard/login"


def probe_script(path: str, api_key: str = "") -> str:
    """Python run inside the API container: one GET to 127.0.0.1:8000 without following redirects, printed as JSON."""
    headers = {"X-API-Key": api_key} if api_key else {}
    return (
        "import json, urllib.error, urllib.request\n"
        "class NoRedirect(urllib.request.HTTPRedirectHandler):\n"
        "    def redirect_request(self, *args, **kwargs):\n"
        "        return None\n"
        f"request = urllib.request.Request('http://127.0.0.1:8000{path}', headers={headers!r})\n"
        "try:\n"
        "    response = urllib.request.build_opener(NoRedirect).open(request, timeout=10)\n"
        "    status, body, location = response.status, response.read().decode(), response.headers.get('location', '')\n"
        "except urllib.error.HTTPError as error:\n"
        "    status, body, location = error.code, error.read().decode(), error.headers.get('location', '')\n"
        "print(json.dumps({'status': status, 'body': body, 'location': location}))\n"
    )


def env_file_text(postgres_password: str, env_key: str) -> str:
    # APP_ENV is deliberately absent: the image's own default (prod) decides, as on a new operator's host.
    return f"POSTGRES_PASSWORD={postgres_password}\nAPI_KEYS={env_key}:default:admin\n"


def compose_command(project: str, compose_file: Path, *args: str) -> list[str]:
    if not project.startswith(PROJECT_PREFIX):
        raise ValueError("refusing to drive a compose project this script did not create")
    return ["docker", "compose", "-p", project, "-f", str(compose_file), *args]


def refusal_command(image: str, env: dict[str, str]) -> list[str]:
    cmd = ["docker", "run", "--rm", "--network", "none", "-e", "RH_AUTO_MIGRATE=false"]
    for key, value in env.items():
        cmd += ["-e", f"{key}={value}"]
    return [*cmd, image]


# --- Docker side ----------------------------------------------------------------------------------------------------


def _run(cmd: list[str], timeout: int = 300, cwd: Path | None = None) -> tuple[int, str]:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, cwd=cwd)
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {timeout}s"
    except FileNotFoundError as exc:
        return 127, f"command not found: {exc}"
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def image_id(name: str) -> str | None:
    code, out = _run(["docker", "image", "inspect", "--format", "{{.Id}}", name], 60)
    return out.strip() if code == 0 else None


def check_refusals(image: str) -> list[Outcome]:
    outcomes = []
    for case, env in REFUSAL_CASES:
        code, output = _run(refusal_command(image, env), 120)
        detail = f"exit {code}" + ("" if REFUSAL_MARKER in output else f", no '{REFUSAL_MARKER}' in the output")
        outcomes.append(Outcome(case, is_refusal(code, output), detail))
    return outcomes


def _probe(project: str, compose_file: Path, path: str, api_key: str = "") -> dict:
    code, out = _run(compose_command(project, compose_file, "exec", "-T", "api", "python", "-c", probe_script(path, api_key)), 60)
    lines = [line for line in out.splitlines() if line.startswith("{")]
    if code != 0 or not lines:
        return {"status": None, "body": "", "location": "", "error": out[-400:]}
    return json.loads(lines[-1])


def check_running_stack(project: str, compose_file: Path, env_key: str) -> list[Outcome]:
    outcomes = []
    demo = _probe(project, compose_file, "/v1/runs", "demo-key")
    outcomes.append(Outcome("a_demo_key_refused", demo.get("status") == 401, f"status {demo.get('status')}"))
    wrong = _probe(project, compose_file, "/v1/runs", "wrong-" + secrets.token_hex(8))
    env = _probe(project, compose_file, "/v1/runs", env_key)
    problem = judge_env_key(env, wrong)
    outcomes.append(Outcome("b_env_key_refused_like_a_wrong_key", problem is None, problem or "status 401, same body"))
    dashboard = _probe(project, compose_file, "/dashboard")
    problem = judge_dashboard(dashboard)
    outcomes.append(Outcome("c2_dashboard_redirects_to_sign_in", problem is None, problem or f"status {dashboard.get('status')}"))
    code, out = _run(compose_command(project, compose_file, "exec", "-T", "api", "python", "-m", "app.jobs.api_keys", "create",
                                     "--tenant", "default", "--role", "admin", "--name", "first-admin-key"), 120)
    lines = [line for line in out.splitlines() if line.startswith("{")]
    first_key = json.loads(lines[-1]).get("plaintext_key", "") if code == 0 and lines else ""
    if not first_key:
        outcomes.append(Outcome("d_first_cli_key_works", False, f"CLI create failed (exit {code})"))
    else:
        used = _probe(project, compose_file, "/v1/runs", first_key)
        outcomes.append(Outcome("d_first_cli_key_works", used.get("status") == 200, f"status {used.get('status')}"))
    return outcomes


def full_check(candidate: str, keep_on_failure: bool = False) -> list[Outcome]:
    version = project_version((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    compose_text = EXAMPLE.read_text(encoding="utf-8")
    problem = compose_default_problem(compose_text, version)
    if problem:
        return [Outcome("compose_default_image", False, problem)]
    outcomes = [Outcome("compose_default_image", True, expected_image(version))]
    candidate_id = image_id(candidate)
    if candidate_id is None:
        return [*outcomes, Outcome("candidate_image", False, f"{candidate} is not a local image; build it first")]
    target = expected_image(version)
    previous = image_id(target)
    project = f"{PROJECT_PREFIX}{secrets.token_hex(4)}"
    workdir = Path(tempfile.mkdtemp(prefix="rh-fresh-deploy-"))
    compose_file = workdir / "docker-compose.yml"
    env_key = "env-" + secrets.token_hex(12)
    try:
        _run(["docker", "tag", candidate_id, target], 60)
        if image_id(target) != candidate_id:  # never let compose fall back to pulling the published image
            # Appended to ``outcomes`` itself, so --keep-on-failure sees this failure in ``finally`` (code review).
            outcomes.append(Outcome("candidate_tagged", False, f"{target} does not point at {candidate}"))
            return outcomes
        compose_file.write_text(without_published_port(compose_text), encoding="utf-8", newline="\n")
        (workdir / ".env").write_text(env_file_text(secrets.token_hex(16), env_key), encoding="utf-8", newline="\n")
        (workdir / "config").mkdir()
        code, out = _run(compose_command(project, compose_file, "up", "-d", "--pull", "missing", "--wait", "api"), 900, cwd=workdir)
        if code != 0:
            outcomes.append(Outcome("stack_started", False, f"exit {code}: {out[-600:]}"))
            return outcomes
        outcomes.append(Outcome("stack_started", True, f"project {project}"))
        outcomes += check_running_stack(project, compose_file, env_key)
        outcomes += check_refusals(target)
        return outcomes
    finally:
        failed = any(not item.ok for item in outcomes)
        if keep_on_failure and failed:
            print(f"kept for inspection: project {project}, directory {workdir}", flush=True)
        else:
            _run(compose_command(project, compose_file, "down", "-v", "--remove-orphans"), 300, cwd=workdir)
            shutil.rmtree(workdir, ignore_errors=True)
        if previous is None:
            _run(["docker", "image", "rm", target], 60)  # removes only the tag; the candidate keeps its own name
        else:
            _run(["docker", "tag", previous, target], 60)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--image", default="rewardhacking-api:latest", help="candidate image (default: the compose build)")
    parser.add_argument("--refusal-only", action="store_true", help="only (c1) and (c3); no database needed")
    parser.add_argument("--keep-on-failure", action="store_true", help="leave the stack up when a check fails")
    args = parser.parse_args(argv)
    if args.refusal_only:
        outcomes = check_refusals(args.image)
    else:
        outcomes = full_check(args.image, keep_on_failure=args.keep_on_failure)
    for item in outcomes:
        print(f"{'PASS' if item.ok else 'FAIL'} {item.case}: {item.detail}", flush=True)
    passed = sum(item.ok for item in outcomes)
    print(f"fresh deploy check: {passed}/{len(outcomes)} passed")
    return 0 if outcomes and passed == len(outcomes) else 1


if __name__ == "__main__":
    sys.exit(main())
