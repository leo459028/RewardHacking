# Developer Guide & Local Setup

> **Guide Version**: `v1.6.7`
> **Python Version**: `>=3.11`
> **Linter**: `ruff`
> **Test Runner**: `pytest` & `scripts/browser_manual_test.py`

This document details the project structure, developer workflows, coding standards, and testing procedures for engineers contributing to **RewardHacking**.

---

## Repository Structure

```text
RewardHacking/
├── app/
│   ├── api/            FastAPI route handlers and dependency injectors
│   ├── core/           Configuration settings (pydantic-settings) and structured logging
│   ├── infra/          Kafka, Redis, and PostgreSQL asynchronous engine clients
│   ├── models/         SQLAlchemy ORM models for runs, checkpoints, and FinOps
│   ├── observability/  Prometheus metrics declarations and HTTP middleware
│   ├── schemas/        Pydantic validation schemas for requests and responses
│   ├── seeds/          Official model pricing YAML catalog seeds
│   ├── services/       Policy engine, prompt sanitizer, evaluator, control plane, FinOps
│   ├── ui/             Jinja2 HTML templates and operational dashboard routes
│   └── workers/        Kafka asynchronous event consumer and bounded tool executor
├── docs/               System documentation and operational guides
├── migrations/         Alembic database migration versions and environment scripts
├── scripts/            Utility scripts (pricing catalog importer, security checker)
├── tests/              Pytest test suite (API, unit, regression, red-team corpus)
├── .env.example        Environment configuration template
├── docker-compose.yml  Multi-container Docker orchestration manifest
├── Makefile            Common development shortcut targets
└── pyproject.toml      Project metadata, dependencies, and build configuration
```

---

## Local Development Workflow

### 1. Environment Setup
The packages come from hash-pinned lists in `requirements/lock/`. They cover Linux x86_64 and Windows AMD64 with CPython 3.11 or later, and no other platform.

Linux:
```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --require-hashes --only-binary=:all: -r requirements/lock/ci-test.txt
cp .env.example .env
```

Windows (PowerShell 5.1):
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --require-hashes --only-binary=:all: -r requirements/lock/ci-test.txt
Copy-Item .env.example .env
```

Other lists are installed the same way, when you need them:

| List | Purpose |
| :--- | :--- |
| `requirements/lock/sandbox-host.txt` | Tests and the Docker SDK for the sandbox checks |
| `requirements/lock/audit.txt` | `pip-audit` for `scripts/dependency_audit.py` |
| `requirements/lock/e2e.txt` | Playwright for `scripts/browser_manual_test.py` |
| `requirements/lock/corpus.txt` | `pyarrow` for `scripts/trace_to_corpus.py` |

Never add `--no-deps`: without it, pip refuses a list that lacks a needed package.

### 2. Running Backing Services
You can run backing services using Docker Compose while executing Python code locally:
```bash
docker compose up -d postgres redis kafka zookeeper
alembic upgrade head
```

### 3. Running the Server Locally
```bash
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

### 4. Running Quality Checks
Before submitting code, always run the linter, security scan, and test suite:
```bash
# Code style and linting
ruff check app tests scripts

# Security and secret leakage scan
python scripts/security_check.py

# Dependency lists (offline)
python scripts/lock_requirements.py --check

# Complete test suite
pytest -q

# Interactive Browser E2E verification (against running Docker stack on :8000)
python scripts/browser_manual_test.py
```

---

## Updating Dependencies

`requirements*.txt`, `docker/sandbox-python/requirements.txt` and `requirements/lock/inputs/*.in` hold the ranges. `scripts/lock_requirements.py` turns them into the lists; never edit a list by hand. The conditions and the SHA-256 of every file are in `requirements/lock/manifest.json`.

You need the exact `uv` version that the manifest names under `tool`, and an installed Python 3.11 or later, given by its path. The script downloads neither: it stops when one is missing.

```bash
# After a change of an input file: same conditions, new lists
python scripts/lock_requirements.py --python <path of python>

# Regular update, at least once per release: only releases that are 14 days old or older
python scripts/lock_requirements.py --python <path of python> --update

# Security release that is newer than that: moves this package and what it needs, and records the advisory
python scripts/lock_requirements.py --python <path of python> --security "name==1.2.3" --advisory GHSA-xxxx-xxxx-xxxx
```

Then check the result, install the new list in a fresh virtual environment, run the tests, and commit the inputs, the lists and the manifest together:

```bash
python scripts/lock_requirements.py --check    # offline; also in Stage 1 and the release gate
python scripts/lock_requirements.py --verify   # also compares hashes and dependencies with PyPI; also in the release gate
python scripts/dependency_audit.py             # known vulnerabilities in every list and in the ranges
```

- **Review every changed list.** `--verify` does not look at extras and platform markers, so it accepts a package that its parent needs only for an extra or a platform that is not used. Another real release inside the ranges passes as well.
- **Generating overwrites.** Without security exceptions, a list edited by hand is replaced without an error; the script prints the version changes, so read them. With exceptions, it refuses to start from a changed list, except with `--update`.
- **Dependabot** changes only the range files, so its Python pull requests fail `--check` on purpose. On that branch, use `--update`: the proposed release is usually newer than the recorded cut-off, which the first command keeps. For a security pull request, use `--security` with its advisory. Then merge by hand.

---

## Adding Database Migrations

When modifying SQLAlchemy models under `app/models/`:

1. Create a new migration revision:
   ```bash
   alembic revision -m "add_new_feature_table"
   ```
2. Implement `upgrade()` and `downgrade()` in the generated script under `migrations/versions/`.
3. Apply the migration:
   ```bash
   alembic upgrade head
   ```
4. Verify database state:
   ```bash
   alembic current
   ```

---

## Dashboard Development Notes

- Forms submitted via HTML dashboard routes use `application/x-www-form-urlencoded` parsed via `request.form()`. The runtime includes `python-multipart` to support this.
- When creating or modifying dashboard routes, ensure both the `GET` view and the corresponding `POST` action are tested in `tests/` to guarantee reliable operation.
- If introducing new Python packages, update `pyproject.toml` together with `requirements.txt` (run time) or `requirements-dev.txt` (tests and tools; never installed into the image), then generate the lists again (Updating Dependencies above).
