.PHONY: setup start test lint format ingest input investigate repair ci

INPUT ?= var/run-input.json
MODEL ?=
DRY_RUN ?=
EVENTS ?= ../incident-lab/var/events.jsonl
RUN_ID ?=
RELEASE ?=
ROUTE ?= /api/search
REPOSITORY ?=

# Файл .env необязателен: в контейнере и CI переменные приходят из окружения.
ENV_FILE := $(if $(wildcard .env),--env-file .env)
RUN := uv run --frozen
EVENT_FILTERS = $(if $(RUN_ID),--run-id "$(RUN_ID)") $(if $(RELEASE),--release "$(RELEASE)")

setup:
	uv sync --frozen

start:
	$(RUN) $(ENV_FILE) incident-agent serve

test:
	$(RUN) pytest

lint:
	$(RUN) ruff check .
	$(RUN) ruff format --check .

format:
	$(RUN) ruff check --fix .
	$(RUN) ruff format .

ingest:
	$(RUN) incident-agent ingest --events "$(EVENTS)" $(EVENT_FILTERS)

# Вход для последнего события маршрута: make input REPOSITORY=LOGIN/incident-lab
input:
	$(RUN) incident-agent input --events "$(EVENTS)" $(EVENT_FILTERS) --route "$(ROUTE)" --repository "$(REPOSITORY)" --output "$(INPUT)"

# Фаза берётся из имени цели, поле phase во входном файле менять не нужно.
investigate repair ci:
	$(RUN) $(ENV_FILE) incident-agent run --phase $@ --input "$(INPUT)" $(if $(MODEL),--model "$(MODEL)") $(if $(DRY_RUN),--dry-run)
