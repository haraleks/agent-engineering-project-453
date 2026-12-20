"""Запуск команд приложения: чистое окружение, лимит времени, завершение всех потомков."""

import atexit
import os
import re
import signal
import subprocess
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

OUTPUT_LIMIT = 64_000
STOP_GRACE_SECONDS = 2.0
POLL_SECONDS = 0.05
# Цвета и прочие управляющие последовательности терминала.
ESCAPES = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

_active: set[int] = set()


@dataclass
class Completed:
    """`code` равен None, если команда не завершилась сама. Причина лежит в `stopped`."""

    code: int | None
    output: str
    stopped: str | None = None


def _signal_group(group: int, number: int) -> None:
    # Группы уже нет. macOS отвечает PermissionError, если в ней остались только зомби.
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(group, number)


def _kill_active() -> None:
    for group in list(_active):
        _signal_group(group, signal.SIGKILL)


# Потоки HTTP-адаптера обрываются вместе с процессом и свой finally не выполняют.
atexit.register(_kill_active)


def handle_termination() -> None:
    """SIGTERM от docker stop и kill завершает команды приложения так же, как Ctrl+C.

    Обработчик SIGINT ставится явно: процесс, запущенный в фоне скриптом, его игнорирует.
    """
    signal.signal(signal.SIGINT, signal.default_int_handler)
    signal.signal(signal.SIGTERM, lambda *_: signal.raise_signal(signal.SIGINT))


def clean_environment(home: Path, temporary: Path) -> dict[str, str]:
    """Окружение собирается заново, поэтому новый ключ в .env сюда не просочится."""
    return {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(home),
        "TMPDIR": str(temporary),
        "LANG": "C.UTF-8",
        "CI": "1",
        "NO_COLOR": "1",
    }


class Running:
    """Запущенная команда и конец её вывода."""

    def __init__(self, process: subprocess.Popen[bytes]) -> None:
        self.process = process
        self._tail = bytearray()
        self.reader = threading.Thread(target=self._drain, daemon=True)
        self.reader.start()

    def _drain(self) -> None:
        while chunk := self.process.stdout.read1(65_536):
            self._tail.extend(chunk)
            del self._tail[:-OUTPUT_LIMIT]

    def output(self) -> str:
        return ESCAPES.sub("", bytes(self._tail).decode("utf-8", "replace"))


@contextmanager
def start_command(
    arguments: list[str], directory: Path, environment: dict[str, str]
) -> Iterator[Running]:
    """Запускает команду. После выхода из блока в её группе не остаётся процессов."""
    # Собственная сессия нужна, чтобы одним сигналом завершить make, pnpm, Vitest и серверы тестов.
    process = subprocess.Popen(
        arguments,
        cwd=directory,
        env=environment,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    _active.add(process.pid)
    running = Running(process)
    try:
        yield running
    finally:
        # Команда могла завершиться, оставив сервер теста. Он держал бы порт и канал вывода.
        _signal_group(process.pid, signal.SIGKILL)
        process.wait()
        _active.discard(process.pid)
        running.reader.join(STOP_GRACE_SECONDS)


def run_command(
    arguments: list[str],
    directory: Path,
    environment: dict[str, str],
    timeout: float,
    stop: threading.Event | None = None,
) -> Completed:
    """Ждёт завершения команды, лимита времени или остановки этапа."""
    deadline = time.monotonic() + timeout
    stopped = None
    with start_command(arguments, directory, environment) as running:
        process = running.process
        while process.poll() is None:
            if stop and stop.is_set():
                stopped = "остановлено вместе с этапом"
            elif time.monotonic() >= deadline:
                stopped = f"превышен лимит {timeout:.0f} с"
            if stopped:
                _signal_group(process.pid, signal.SIGTERM)
                with suppress(subprocess.TimeoutExpired):
                    process.wait(STOP_GRACE_SECONDS)
                break
            time.sleep(POLL_SECONDS)
    return Completed(None if stopped else process.returncode, running.output(), stopped)
