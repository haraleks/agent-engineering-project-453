.PHONY: setup start test lint format ingest investigate repair

INPUT ?= var/run-input.json
MODEL ?=
DRY_RUN ?=
EVENTS ?= ../incident-lab/var/events.jsonl
RUN_ID ?=
RELEASE ?=

# Файл .env необязателен: в контейнере и CI переменные приходят из окружения.
ENV_FILE := $(if $(wildcard .env),--env-file .env)
RUN := uv run --frozen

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
	$(RUN) incident-agent ingest --events "$(EVENTS)" $(if $(RUN_ID),--run-id "$(RUN_ID)") $(if $(RELEASE),--release "$(RELEASE)")

# Фаза берётся из имени цели, поле phase во входном файле менять не нужно.
investigate repair:
	$(RUN) $(ENV_FILE) incident-agent run --phase $@ --input "$(INPUT)" $(if $(MODEL),--model "$(MODEL)") $(if $(DRY_RUN),--dry-run)
