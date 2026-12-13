# One name for every routine command. CI runs the same targets, so "works on my machine" and
# "works in CI" mean the same thing. See them all: make help
.DEFAULT_GOAL := help
.PHONY: help install hooks lint format typecheck test cov pre-commit check up down ingest eval load clean

help: ## Show this list
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F ':.*## ' '{printf "  %-12s %s\n", $$1, $$2}'

install: ## Install the exact dependency versions from uv.lock
	uv sync --frozen

hooks: ## Turn on the pre-commit checks for this clone (once)
	uv run pre-commit install

lint: ## Look for mistakes in the code without running it, and check its style (ruff)
	uv run ruff check .
	uv run ruff format --check .

format: ## Rewrite the code in one style (ruff format)
	uv run ruff format .

typecheck: ## Check that types fit together (mypy --strict, set in pyproject.toml)
	uv run mypy app mcp_server eval

test: ## Quick tests: no Weaviate, no paid model calls
	uv run pytest -m "not integration"

cov: ## All tests with coverage; fails under the limit in pyproject.toml. Needs Weaviate
	uv run pytest --cov

pre-commit: ## Run every pre-commit hook on every file
	uv run pre-commit run --all-files

check: lint typecheck test ## What to run before pushing

up: ## Start the whole stack in Docker
	docker compose up -d --build

down: ## Stop the stack; data stays in the volumes
	docker compose down

ingest: ## Load the runbooks into Weaviate
	docker compose run --rm api python -m app.ingest

eval: ## The whole exam for the AI; costs a little money
	uv run --env-file .env python -m eval.gate

load: ## The k6 load test against the running stack (see docs/rehearsals/load-test.md)
	k6 run load/api.js

clean: ## Remove caches and coverage files
	rm -rf .pytest_cache .ruff_cache .mypy_cache .coverage htmlcov
