"""Запуск команд приложения: чистое окружение, лимит времени, завершение всех потомков."""

import atexit
import os
import re
import signal
import subprocess
import threading
import time
from contextlib import suppress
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


def run_command(
    arguments: list[str],
    directory: Path,
    environment: dict[str, str],
    timeout: float,
    stop: threading.Event | None = None,
) -> Completed:
    """Возвращает конец вывода команды. После выхода в её группе не остаётся процессов."""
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
    tail = bytearray()

    def drain() -> None:
        while chunk := process.stdout.read1(65_536):
            tail.extend(chunk)
            del tail[:-OUTPUT_LIMIT]

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    deadline = time.monotonic() + timeout
    stopped = None
    try:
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
    finally:
        # Команда могла завершиться, оставив сервер теста. Он держал бы порт и канал вывода.
        _signal_group(process.pid, signal.SIGKILL)
        process.wait()
        _active.discard(process.pid)
        reader.join(STOP_GRACE_SECONDS)
    output = ESCAPES.sub("", bytes(tail).decode("utf-8", "replace"))
    return Completed(None if stopped else process.returncode, output, stopped)
