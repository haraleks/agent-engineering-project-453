.PHONY: setup start test lint format investigate

INPUT ?= var/run-input.json
MODEL ?=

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

investigate:
	$(RUN) $(ENV_FILE) incident-agent run --input "$(INPUT)" $(if $(MODEL),--model "$(MODEL)")
