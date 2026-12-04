RUN := uv run --locked

install:
	uv sync --locked

lint:
	$(RUN) ruff check .

format:
	$(RUN) ruff check --fix .
	$(RUN) ruff format .

format-check:
	$(RUN) ruff format --check .

types:
	$(RUN) mypy

test:
	$(RUN) pytest -q

test-cov:
	$(RUN) pytest --cov --cov-report=term-missing
	rm -rf dist
	uv build
	uv run --isolated --no-project --with dist/*.whl imgtrail --help >/dev/null

mutation:
	$(RUN) mutmut run
	test -z "$$($(RUN) mutmut results)"

check: lint format-check types test

.PHONY: install lint format format-check types test test-cov mutation check
