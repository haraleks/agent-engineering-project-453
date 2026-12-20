"""Команды приложения incident-lab в рабочей копии: установка, проверки, регрессия."""

import json
import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any
from uuid import uuid4

from .contracts import Refusal
from .process import Completed, Running, clean_environment, run_command, start_command
from .workspace import Workspace, var_dir

INSTALL_TIMEOUT_SECONDS = 300.0
COMMAND_TIMEOUT_SECONDS = 120.0
MAX_REPORT_BYTES = 8_000_000
MAX_OUTPUT = 8_000
MAX_MESSAGE = 1_000
# Первые шесть признаков взяты из контракта. Последний так же означает отсутствующий экспорт:
# Vitest не замечает его при загрузке и падает только на вызове.
IMPORT_ERRORS = (
    "ERR_MODULE_NOT_FOUND",
    "MODULE_NOT_FOUND",
    "Cannot find module",
    "Failed to resolve import",
    "does not provide an export",
    "Transform failed",
    "(0 , __vite_ssr_import_",
)


def is_test(path: str) -> bool:
    return path.startswith("tests/") and path.endswith(".test.ts")


def store_dir() -> Path:
    return Path(os.environ.get("APP_PNPM_STORE") or var_dir() / "pnpm-store").resolve()


def read_report(path: Path, tests: set[Path]) -> dict[str, Any]:
    """Считает упавшие тесты и ошибки запуска в JSON-отчёте Vitest.

    Vitest 5 не пишет numRuntimeErrorTestSuites, поэтому ошибкой запуска считается
    и упавший файл без единого упавшего теста: не загрузился сам или сломался beforeAll.
    """
    try:
        if path.stat().st_size > MAX_REPORT_BYTES:
            raise ValueError("report is too large")
        report = json.loads(path.read_text(encoding="utf-8"))
        suites = [(Path(suite["name"]).resolve(), suite) for suite in report["testResults"]]
        errors, messages = int(report.get("numRuntimeErrorTestSuites") or 0), []
        passed = failed = skipped = 0
        for name, suite in suites:
            if name not in tests:
                continue
            broken = False
            results = suite["assertionResults"]
            failures = [test for test in results if test.get("status") == "failed"]
            passing = sum(test.get("status") == "passed" for test in results)
            if suite.get("status") == "failed" and not failures:
                broken = True
                messages.append(f"{name.name}: {str(suite.get('message'))[:MAX_MESSAGE]}")
            for test in failures:
                text = "\n".join(map(str, test.get("failureMessages") or []))
                broken = broken or any(sign in text for sign in IMPORT_ERRORS)
                messages.append(f"FAIL {test.get('fullName')}\n{text[:MAX_MESSAGE]}")
            passed += passing
            failed += len(failures)
            skipped += len(results) - passing - len(failures)
            errors += broken
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        output = f"нет отчёта Vitest: {type(error).__name__}"
        return {"passed": 0, "failed": 0, "skipped": 0, "errors": 1, "output": output}
    output = "\n\n".join(messages)
    return {
        "passed": passed,
        "failed": failed,
        "skipped": skipped,
        "errors": errors,
        "output": output,
    }


class Application:
    """Код приложения и тесты модели исполняются только здесь."""

    def __init__(self, workspace: Workspace, stop: threading.Event | None = None) -> None:
        self.workspace = workspace
        self.stop = stop
        self._installed = False
        self._home = workspace.directory / "home"
        self._temporary = workspace.directory / "tmp"

    def _environment(self) -> dict[str, str]:
        for directory in (self._home, self._temporary):
            directory.mkdir(exist_ok=True)
        return clean_environment(self._home, self._temporary)

    @contextmanager
    def serve(self, settings: dict[str, str]) -> Iterator[Running]:
        """Сервер приложения из рабочей копии. После выхода из блока он остановлен."""
        environment = {**self._environment(), **settings}
        with start_command(["node", "src/server.ts"], self.workspace.root, environment) as server:
            yield server

    def run(self, arguments: list[str], timeout: float) -> Completed:
        try:
            done = run_command(
                arguments, self.workspace.root, self._environment(), timeout, self.stop
            )
        except OSError as error:
            return Completed(None, "", f"{arguments[0]}: {error.strerror}")
        done.output = self.relative(done.output)
        return done

    def relative(self, text: str) -> str:
        """Пути этой машины не нужны ни модели, ни сохранённому результату."""
        for path, name in ((self.workspace.root, "."), (self.workspace.directory, "..")):
            text = text.replace(str(path), name)
        return text

    def install(self, timeout: float = INSTALL_TIMEOUT_SECONDS) -> None:
        """Ставит зависимости из хранилища. Скрипты пакетов при установке не запускаются."""
        if self._installed:
            return
        arguments = ["pnpm", "install", "--frozen-lockfile", "--ignore-scripts"]
        arguments += ["--prefer-offline", "--store-dir", str(store_dir())]
        # Здесь pnpm помнит, что lock-файл уже сверен с политиками реестра. HOME у команд пустой,
        # и без этого кэша сверка каждый раз шла бы в сеть.
        arguments.append(f"--config.cacheDir={store_dir() / 'cache'}")
        # С жёсткими ссылками тест мог бы испортить общее хранилище для следующих запусков.
        arguments += ["--package-import-method", "clone-or-copy"]
        done = self.run(arguments, timeout)
        if done.code != 0:
            reason = done.stopped or f"код выхода {done.code}"
            raise Refusal("APPLICATION_SETUP_FAILED", f"{reason}\n{done.output.strip()[-600:]}")
        self._installed = True

    def format(self, paths: list[str], timeout: float = COMMAND_TIMEOUT_SECONDS) -> None:
        """Форматирует только файлы модели. Ошибку разбора покажет сама проверка."""
        if paths:
            self.run(["pnpm", "exec", "oxfmt", *paths], timeout)

    def run_checks(self, timeout: float = COMMAND_TIMEOUT_SECONDS) -> dict[str, Any]:
        output = ""
        for target in ("test", "lint"):
            done = self.run(["make", target], timeout)
            output += f"$ make {target}\n{done.output.strip()}\n"
            if done.code != 0:
                reason = done.stopped or f"код выхода {done.code}"
                return {"passed": False, "output": f"{output[-MAX_OUTPUT:]}make {target}: {reason}"}
        return {"passed": True, "output": output[-MAX_OUTPUT:]}

    def _run_tests(self, tests: list[str], timeout: float) -> tuple[Completed, dict[str, Any]]:
        """Запускает только указанные файлы. Итог берётся из отчёта, а не из вывода."""
        report = self.workspace.directory / f"vitest-{uuid4().hex}.json"
        arguments = ["pnpm", "exec", "vitest", "run", *tests]
        arguments += ["--reporter=json", f"--outputFile={report}"]
        done = self.run(arguments, timeout)
        parsed = read_report(report, {(self.workspace.root / path).resolve() for path in tests})
        with suppress(OSError):
            report.unlink()
        details = [self.relative(parsed["output"]), done.output.strip()]
        details.append(done.stopped or f"код выхода {done.code}")
        parsed["output"] = "\n\n".join(filter(None, details))[-MAX_OUTPUT:]
        return done, parsed

    def check_regression(
        self, tests: list[str], timeout: float = COMMAND_TIMEOUT_SECONDS
    ) -> dict[str, Any]:
        """Исполняет новые тесты на исходных src и public, затем возвращает кандидата."""
        with self.workspace.base_sources():
            done, parsed = self._run_tests(tests, timeout)
        return {
            "failedOnBase": bool(done.code) and parsed["failed"] > 0 and parsed["errors"] == 0,
            "failedTests": parsed["failed"],
            "passedTests": parsed["passed"],
            "runtimeErrors": parsed["errors"],
            "tests": tests,
            "output": parsed["output"],
        }

    def check_candidate(self, regression: dict[str, Any]) -> dict[str, Any]:
        """Новые тесты, затем все тесты и линтер на коде кандидата.

        Зелёного кода выхода мало: тест, который на исправленном коде пропускает сам себя,
        тоже завершает Vitest успешно. Поэтому исполниться должно не меньше тестов, чем на базе.
        """
        done, parsed = self._run_tests(regression["tests"], COMMAND_TIMEOUT_SECONDS)
        expected = regression["failedTests"] + regression["passedTests"]
        summary = (
            f"Новые тесты на кандидате: прошли {parsed['passed']} из {expected}, "
            f"упали {parsed['failed']}, пропущены {parsed['skipped']}"
        )
        clean = not (parsed["failed"] or parsed["skipped"] or parsed["errors"])
        if done.code != 0 or not clean or parsed["passed"] < expected:
            return {"passed": False, "output": f"{summary}\n{parsed['output']}"}
        checks = self.run_checks()
        return {"passed": checks["passed"], "output": f"{summary}\n{checks['output']}"}
