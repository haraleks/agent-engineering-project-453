# Агент разбора инцидентов

[![hexlet-check](https://github.com/haraleks/agent-engineering-project-453/actions/workflows/hexlet-check.yml/badge.svg)](https://github.com/haraleks/agent-engineering-project-453/actions)

Соберите workflow с агентом на OpenAI Agents SDK. Получайте ошибки приложения, расследуйте причины и открывайте проверенные PR. Выбирайте Python или TypeScript.

Учебный проект Хекслета: https://ru.hexlet.io/programs/agent-engineering


## Что умеет сейчас

Готова фаза `investigate`. Одна команда берёт событие и ревизию приложения, модель сама читает событие и исходники через инструменты, обычный код проверяет отчёт и создаёт issue в вашем репозитории приложения. Фазы `repair` и `ci`, операция `ingest` и инструменты записи пока возвращают явный отказ.

## Стек

- Python 3.14, uv, OpenAI Agents SDK 0.27.0
- Модель Claude Opus 5.5 (`claude-opus-5-5`) через SDK `anthropic` 2.23.0, подключённый к Runner как `Model`. Альтернатива: OpenAI Responses API
- pytest, ruff
- Docker-образ с Node 26 и pnpm 12.11.2 для приложения incident-lab

## Установка

Нужны [uv](https://docs.astral.sh/uv/), Git и `make`.

```bash
git clone https://github.com/haraleks/agent-engineering-project-453.git
cd agent-engineering-project-453
make setup
cp .env.example .env
```

В `.env` задайте `ANTHROPIC_API_KEY` и `GITHUB_TOKEN`. Ключ создаётся в [Claude Console](https://platform.claude.com/settings/keys). Для GitHub создайте fine-grained token только на свой репозиторий `incident-lab` с правом Issues: Read and write. Файл `.env` не попадает в Git и в образ.

## Расследование инцидента

1. Скопируйте пример входа: `mkdir -p var && cp examples/run-input.json var/run-input.json`.
2. Замените `repository.url`, `repository.ref`, `github.repository` и `event`. Событие возьмите из `var/events.jsonl` своего приложения. Его `release` обязан совпадать с `repository.ref`, поэтому приложение запускайте с `RELEASE=$(git rev-parse HEAD)`, а коммит отправьте на GitHub.
3. Задайте модель: `"model": {"provider": "anthropic", "id": "claude-opus-5-5"}`. Для OpenAI укажите `provider=openai`, id модели с поддержкой инструментов и structured outputs, а ключ передайте в `OPENAI_API_KEY`.
4. Запустите workflow. Необязательный параметр `MODEL` заменяет `model.id` из файла.

```bash
make investigate INPUT=var/run-input.json
```

Команда печатает результат в JSON. При исходах `ISSUE_OPENED`, `INVESTIGATED` (вход без `github`) и `DRY_RUN` она завершается успешно, при остальных с ошибкой. Повторный запуск находит прежнюю issue по ключу инцидента и не создаёт вторую.

| Файл | Содержимое |
| --- | --- |
| `var/runs/RUN_ID/journal.jsonl` | Выполненные действия по порядку: обращения к модели, инструменты, запросы к GitHub |
| `var/runs/RUN_ID/result.json` | Итоговый статус, отчёт, свидетельства и полный trace |
| `statePath` из входа | Ключ инцидента, релиз, стадия и ссылка на issue |

`mode=live` означает настоящую модель, `mode=mock` скриптовую (`model.provider=scripted`).

## Ограничения запуска

| Поле `config` | По умолчанию | Код остановки |
| --- | --- | --- |
| `maxTurns` | 25 | `TURN_BUDGET` |
| `maxToolCalls` | 50 | `TOOL_BUDGET` |
| `maxModelCalls` | 40 | `MODEL_BUDGET` |
| `timeoutMs` | 600000 | `TIME_BUDGET` |
| `outputBytes` | 26000 | `OUTPUT_LIMIT` в ответе инструмента |

Issue создаётся только после принятого отчёта. Каждый факт ссылается на реально прочитанное событие или участок кода. Проверка подтверждает существование ссылок, но не истинность вывода модели, поэтому отчёт читает человек.

Токен GitHub отправляется только на `https://api.github.com`. В контекст модели, журнал и дочерние процессы ключи не передаются.

## HTTP-адаптер и Docker

`make start` слушает `HOST` и `PORT`, по умолчанию `0.0.0.0:8080`. Доступны `GET /health` и `POST /check` по контракту [docs/contracts.md](docs/contracts.md). Авторизации у адаптера нет, не открывайте его наружу.

```bash
docker build -t incident-agent .
docker run --rm -p 127.0.0.1:8080:8080 incident-agent
```

## Разработка

```bash
make test
make lint
```

Тесты подменяют только ответы модели и GitHub. Runner из SDK, инструменты и Git в них настоящие, ключи не нужны.

Публикацию можно проверить без записей в GitHub. Запустите подставной сервер и укажите его адрес в `github.apiBase`.

```bash
npx @hexlet/agent-engineering-incident-agent-server start --repo ../incident-lab
```

---

<details>
<summary>Автоматические тесты Хекслета</summary>

Тесты запускаются на каждый коммит. За запуск отвечает файл `.github/workflows/hexlet-check.yml` — не удаляйте и не переименовывайте ни его, ни репозиторий.

</details>

## О Хекслете

[Хекслет](https://ru.hexlet.io/) — школа программирования: авторские программы обучения с практикой, поддержкой наставников и реальными проектами, которые остаются в резюме. Этот репозиторий — один из таких проектов.
