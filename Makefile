.PHONY: install test test-v init-db run worker export docker-build docker-up docker-down docker-logs

VENV ?= .venv
PYTHON = $(VENV)/bin/python3
PIP = $(VENV)/bin/pip
PYTEST = $(VENV)/bin/pytest

install:
	python3 -m venv $(VENV)
	$(PIP) install --upgrade pip
	$(PIP) install -e ".[dev]"

test:
	$(PYTEST) -v

init-db:
	$(PYTHON) -m cgu_lakehouse.cli init-db

run:
	$(PYTHON) -m cgu_lakehouse.cli serve --host 0.0.0.0 --port 8000

worker:
	$(PYTHON) -m cgu_lakehouse.cli worker --workers 6 --batch-size 24

export:
	$(PYTHON) -m cgu_lakehouse.cli export

docker-build:
	docker compose build

docker-up:
	docker compose up -d

docker-down:
	docker compose down

docker-logs:
	docker compose logs -f
