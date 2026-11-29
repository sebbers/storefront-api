.PHONY: setup api migrate migrate-down test lint fmt types check contract contract-check

CONTRACTS ?= ../storefront-contracts

setup:            ## install dependencies
	uv sync

api:              ## FastAPI on :8000 with reload
	uv run uvicorn app.main:app --reload --port 8000

migrate:
	uv run alembic upgrade head

migrate-down:
	uv run alembic downgrade -1

test:
	uv run pytest

lint:
	uv run ruff check . && uv run ruff format --check .

fmt:
	uv run ruff format . && uv run ruff check --fix .

types:
	uv run mypy

check: lint types test   ## what CI runs

contract:         ## write the API's schema into storefront-contracts and regenerate its types
	uv run python -m scripts.dump_openapi > $(CONTRACTS)/openapi.json
	cd $(CONTRACTS) && npm run gen
	@echo "Now commit and tag in $(CONTRACTS)."

contract-check:   ## fail if the API's schema differs from the published contract
	uv run python -m scripts.dump_openapi | diff -u $(CONTRACTS)/openapi.json - \
	  && echo "API matches the published contract"
