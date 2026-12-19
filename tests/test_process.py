import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from incident_agent.process import OUTPUT_LIMIT, clean_environment, run_command

# Запускает потомка, который сам не завершится, и печатает его pid.
SPAWN = (
    "import subprocess, sys, time;"
    "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']);"
    "print(child.pid, flush=True);"
)


def python(code, tmp_path, timeout=10.0, stop=None):
    environment = clean_environment(tmp_path, tmp_path)
    return run_command([sys.executable, "-c", code], tmp_path, environment, timeout, stop)


def is_alive(pid):
    """Зомби не считается живым: он ждёт, когда родитель прочитает код выхода."""
    if sys.platform == "linux":
        try:
            # После имени в скобках идёт состояние процесса. В образе нет ps.
            return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0] != "Z"
        except FileNotFoundError, ProcessLookupError:
            return False
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    return state.stdout.strip()[:1] not in {"", "Z"}


def wait_until_dead(pid):
    for _ in range(40):
        if not is_alive(pid):
            return True
        time.sleep(0.05)
    return False


def test_exit_code_and_output(tmp_path):
    done = python("import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)", tmp_path)
    assert (done.code, done.stopped) == (3, None)
    assert "out" in done.output
    assert "err" in done.output


def test_environment_has_no_keys(tmp_path, monkeypatch):
    for name in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GITHUB_TOKEN", "ANY_OTHER_SECRET"):
        monkeypatch.setenv(name, "bait-value")
    done = python("import os; print(dict(os.environ))", tmp_path)
    assert "bait-" not in done.output
    assert str(tmp_path) in done.output


def test_output_keeps_the_end(tmp_path):
    done = python(f"print('x' * {OUTPUT_LIMIT * 3}); print('end')", tmp_path)
    assert len(done.output) <= OUTPUT_LIMIT
    assert done.output.endswith("end\n")


def test_timeout_kills_children(tmp_path):
    started = time.monotonic()
    done = python(SPAWN + "time.sleep(60)", tmp_path, timeout=1.0)
    assert done.code is None
    assert "лимит" in done.stopped
    assert time.monotonic() - started < 8
    assert wait_until_dead(int(done.output))


def test_child_left_after_success_is_killed(tmp_path):
    done = python(SPAWN, tmp_path)
    assert done.code == 0
    assert wait_until_dead(int(done.output))


def test_process_ignoring_sigterm_is_killed(tmp_path):
    code = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"
    started = time.monotonic()
    assert python(code, tmp_path, timeout=0.5).code is None
    assert time.monotonic() - started < 8


def test_stop_event_interrupts_command(tmp_path):
    stop = threading.Event()
    threading.Timer(0.5, stop.set).start()
    started = time.monotonic()
    done = python("import time; time.sleep(60)", tmp_path, timeout=60, stop=stop)
    assert done.code is None
    assert time.monotonic() - started < 8


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM])
def test_agent_termination_kills_command(tmp_path, number):
    """Агент остановлен посреди команды приложения. Потомков остаться не должно."""
    pid_file = tmp_path / "pid"
    command = SPAWN + f"open({str(pid_file)!r}, 'w').write(str(child.pid)); time.sleep(60)"
    agent = (
        "import sys; from pathlib import Path;"
        "from incident_agent.process import handle_termination, run_command;"
        "handle_termination();"
        f"run_command([sys.executable, '-c', {command!r}], Path({str(tmp_path)!r}), {{}}, 60)"
    )
    root = Path(__file__).parent.parent
    process = subprocess.Popen([sys.executable, "-c", agent], cwd=root, stderr=subprocess.DEVNULL)
    for _ in range(100):
        if pid_file.exists() and pid_file.read_text():
            break
        time.sleep(0.05)
    os.kill(process.pid, number)
    process.wait(10)
    assert wait_until_dead(int(pid_file.read_text()))
