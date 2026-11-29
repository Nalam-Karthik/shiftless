.PHONY: install up down test lint lint-migrations experiment experiment-unsafe experiment-safe app

# PYTHONPATH instead of relying on the editable install's .pth file, which macOS can mark hidden
# (Python 3.13 then skips it).
export PYTHONPATH := .
PY := .venv/bin/python

install:
	uv venv --python 3.13 .venv && uv pip install --python $(PY) -e ".[dev]"

up:
	docker compose up -d --wait

down:
	docker compose down

test: up
	.venv/bin/pytest -q --cov=shiftless --cov-report=term-missing

lint:
	.venv/bin/ruff check . && .venv/bin/ruff format --check .

# What CI runs on every PR: fails on any error-level finding in the migration chain.
lint-migrations:
	$(PY) -m shiftless.lint.cli

app:
	.venv/bin/uvicorn shiftless.app:app --port 8091

experiment: up
	$(PY) experiments/run.py both

experiment-unsafe: up
	$(PY) experiments/run.py unsafe

experiment-safe: up
	$(PY) experiments/run.py safe
