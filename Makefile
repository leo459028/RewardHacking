.PHONY: install test run lint migrate

install:
	python -m pip install --require-hashes --only-binary=:all: -r requirements/lock/ci-test.txt

test:
	pytest -q

migrate:
	alembic upgrade head

run:
	alembic upgrade head
	uvicorn app.main:app --reload

lint:
	ruff check app tests
