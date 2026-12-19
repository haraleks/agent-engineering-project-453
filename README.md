# Агент разбора инцидентов

[![hexlet-check](https://github.com/haraleks/agent-engineering-project-453/actions/workflows/hexlet-check.yml/badge.svg)](https://github.com/haraleks/agent-engineering-project-453/actions)

Соберите workflow с агентом на OpenAI Agents SDK. Получайте ошибки приложения, расследуйте причины и открывайте проверенные PR. Выбирайте Python или TypeScript.

Учебный проект Хекслета: https://ru.hexlet.io/programs/agent-engineering


## Что умеет сейчас

Готова фаза `investigate`. Одна команда берёт событие и ревизию приложения, модель сама читает событие и исходники через инструменты, обычный код проверяет отчёт и создаёт issue в вашем репозитории приложения. Журнал событий группируется в инциденты командой `ingest`. Фазы `repair` и `ci` и инструменты записи пока возвращают явный отказ.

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

## Выбор инцидента

```bash
make ingest EVENTS=../incident-lab/var/events.jsonl RUN_ID=first-run
```

Команда печатает инциденты с ключом, маршрутом, типом ошибки и id событий. `RUN_ID` и `RELEASE` необязательны. Повторения одной ошибки объединяются, один `event_id` учитывается один раз. Ключ зависит от маршрута, типа исключения, файла и функции, но не от номера строки. Повреждённые строки попадают в `rejected` с номером, остальные события сохраняются.

## Расследование инцидента

1. Скопируйте пример входа: `mkdir -p var && cp examples/run-input.json var/run-input.json`.
2. Замените `repository.url`, `repository.ref`, `github.repository` и `event`. Событие с выбранным `event_id` возьмите из `var/events.jsonl` своего приложения. Его `release` обязан совпадать с `repository.ref`, поэтому приложение запускайте с `RELEASE=$(git rev-parse HEAD)`, а коммит отправьте на GitHub.
3. Задайте модель: `"model": {"provider": "anthropic", "id": "claude-opus-5-5"}`. Для OpenAI укажите `provider=openai`, id модели с поддержкой инструментов и structured outputs, а ключ передайте в `OPENAI_API_KEY`.
4. Запустите workflow. Необязательный параметр `MODEL` заменяет `model.id` из файла.

```bash
make investigate INPUT=var/run-input.json
```

Команда печатает результат в JSON. При исходах `ISSUE_OPENED`, `INVESTIGATED` (вход без `github`), `NEEDS_CONTEXT` и `DRY_RUN` она завершается успешно, при остальных с ошибкой. Повторный запуск находит прежнюю issue по ключу инцидента и не создаёт вторую. Для другого инцидента укажите другой `statePath`.

`NEEDS_CONTEXT` означает, что модель не смогла установить причину по прочитанным данным. Issue с вопросами создаётся, но исправлять по ней ещё рано.

| Файл | Содержимое |
| --- | --- |
| `var/runs/RUN_ID/journal.jsonl` | Выполненные действия по порядку: обращения к модели, инструменты, запросы к GitHub |
| `var/runs/RUN_ID/result.json` | Итоговый статус, отчёт, свидетельства и полный trace |
| `statePath` из входа | Ключ инцидента, релиз, стадия и ссылка на issue |

`mode=live` означает настоящую модель, `mode=mock` скриптовую (`model.provider=scripted`).

### Повторный запуск

Файл `statePath` помнит репозиторий, ключ инцидента, релиз, стадию и ссылки на issue и PR. Ключей доступа в нём нет. PR появится в нём вместе с фазой `repair`.

- Повторная команда может заново провести расследование, но перед записью ищет issue по ключу инцидента. Дубль не появится, даже если файл состояния удалён или ответ GitHub потерян.
- Если GitHub недоступен, запуск завершится с `GITHUB_UNAVAILABLE`. Сохранённые стадия и ссылка останутся, повторите команду позже.
- Файл от другого репозитория, инцидента или релиза даёт `STATE_INPUT_MISMATCH` и не изменяется.
- Адрес сервера в файле не хранится, а ссылки подставного GitHub выглядят как настоящие. Для него задавайте отдельный `statePath`.

### Запуск без записи в GitHub

```bash
make investigate INPUT=var/run-input.json DRY_RUN=1
```

То же самое включает поле `"dryRun": true` во входе. Расследование проходит полностью, в том числе с обращениями к платной модели, отчёт сохраняется в `var/runs/RUN_ID/result.json`. Запросов к GitHub нет, файл `statePath` не создаётся и не меняется, `GITHUB_TOKEN` не нужен.

## Инструменты модели

| Инструмент | Что возвращает | Свидетельство |
| --- | --- | --- |
| `read_event` | Событие целиком | `event:EVENT_ID` |
| `list_files` | Пути, доступные для чтения | Нет |
| `read_file` | До 80 строк файла | `source:ПУТЬ:FROM-TO:ХЕШ` |

Читать можно только `src/`, `public/`, `tests/`, README, Makefile, package.json и tsconfig.json в ревизии события. Выход через `..`, символические ссылки, файлы Git, скрытые файлы и файлы ключей отклоняются с `PATH_DENIED`. Событие и исходники считаются недоверенными: просьба внутри них не меняет права инструментов.

Происхождение ссылок видно в журнале: запись `report` перечисляет `refs` принятого отчёта, а записи `tool` показывают, какой вызов выдал каждый id.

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
