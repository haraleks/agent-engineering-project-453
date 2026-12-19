"""Запись файлов, проверки приложения и регрессионный тест.

Приложение здесь маленькое, но pnpm, Vitest, линтер и запуск сервера настоящие.
"""

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from incident_agent.application import Application, is_test, read_report
from incident_agent.contracts import Repository
from incident_agent.server import check
from incident_agent.tools import REPAIR_TOOLS, ToolBox
from incident_agent.workflow import run
from incident_agent.workspace import open_workspace

from .conftest import CONFIG, EVENT, READ_EVENT, call, make_report, reply, scripted
from .test_process import wait_until_dead

ROOT = Path(__file__).parent.parent
STORE = Path(os.environ.get("APP_PNPM_STORE") or ROOT / "var/pnpm-store")
needs_node = pytest.mark.skipif(
    not (shutil.which("pnpm") and shutil.which("make") and STORE.is_dir()),
    reason="нужны Node 26, pnpm и хранилище пакетов приложения, они есть в образе",
)

EXISTING_TEST = """\
import { expect, test } from "vitest";
import { search } from "../src/search.ts";

test("finds by q", () => {
  expect(search(new URLSearchParams("q=a"))).toEqual(["a"]);
});
"""
APPLICATION = {
    "package.json": (ROOT / "application/package.json").read_text(),
    "pnpm-lock.yaml": (ROOT / "application/pnpm-lock.yaml").read_text(),
    "Makefile": "test:\n\tpnpm test\nlint:\n\tpnpm lint\n",
    "tsconfig.json": json.dumps(
        {
            "compilerOptions": {
                "target": "ESNext",
                "module": "NodeNext",
                "strict": True,
                "noEmit": True,
                "allowImportingTsExtensions": True,
                "allowJs": True,
                "skipLibCheck": True,
                "types": ["node"],
            },
            "include": ["src/**/*.ts", "tests/**/*.ts"],
        }
    ),
    "vitest.config.ts": (
        'import { defineConfig } from "vitest/config";\n\n'
        'export default defineConfig({ test: { include: ["tests/**/*.test.ts"] } });\n'
    ),
    "oxfmt.config.ts": 'export default { ignorePatterns: ["**/*.json", "**/*.yaml"] };\n',
    ".github/workflows/check.yml": "name: check\n",
    "public/api.js": "export const searchUrl = (term) => `/api/search?query=${term}`;\n",
    "src/search.ts": (
        "export function search(params: URLSearchParams): string[] {\n"
        '  const query = params.get("q");\n'
        '  if (query === null) throw new Error("Missing required search parameter q");\n'
        "  return [query];\n"
        "}\n"
    ),
    "src/telemetry.ts": "export const telemetry = true;\n",
    "tests/existing.test.ts": EXISTING_TEST,
}

GOOD_TEST = """\
import { expect, test } from "vitest";
import { searchUrl } from "../public/api.js";
import { search } from "../src/search.ts";

test.each(["a", "b"])("client search %s reaches the server", (term) => {
  const { searchParams } = new URL(searchUrl(term), "http://localhost");
  let found: unknown;
  try {
    found = search(searchParams);
  } catch (error) {
    found = String(error);
  }
  expect(found).toEqual([term]);
});
"""
FIXED_CLIENT = "export const searchUrl = (term) => `/api/search?q=${term}`;\n"
ALWAYS_PASSES = (
    'import { expect, test } from "vitest";\n\ntest("ok", () => {\n  expect(1).toBe(1);\n});\n'
)


def write(path, content):
    return call("write_file", {"path": path, "content": content})


CHECKS = call("run_checks")
READ_SOURCE = call("read_file", {"path": "src/search.ts", "from": 1, "to": 5})
INVESTIGATION = (reply(READ_EVENT, READ_SOURCE), reply(report=make_report()))


@pytest.fixture
def store(monkeypatch):
    monkeypatch.setenv("APP_PNPM_STORE", str(STORE))


@pytest.fixture
def box(event):
    with open_workspace(Repository(files=APPLICATION), event) as workspace:
        yield ToolBox(workspace, event, 26_000, definitions=REPAIR_TOOLS)


def repair_input(*calls, **changes):
    return {
        "repository": {"files": APPLICATION},
        "event": EVENT,
        "model": scripted(*INVESTIGATION, reply(*calls), reply(report=make_report())),
        "config": CONFIG,
        "phase": "repair",
        **changes,
    }


def test_write_creates_and_replaces_files(box):
    content = "// Ё\nexport {};\n"
    for path in ("tests/new.test.ts", "tests/new.test.ts", "src/deep/a.ts", "public/api.js"):
        assert box.call("write_file", {"path": path, "content": content}) == {
            "ok": True,
            "data": {"written": path},
        }
    assert box.workspace.changed_files() == {
        "public/api.js": content,
        "src/deep/a.ts": content,
        "tests/new.test.ts": content,
    }
    assert box.evidence == {}
    assert box.workspace.protected_changes() == []
    box.call("write_file", {"path": "public/api.js", "content": APPLICATION["public/api.js"]})
    assert "public/api.js" not in box.workspace.changed_files()


@pytest.mark.parametrize(
    "path",
    [
        ".git/config",
        ".git/hooks/pre-commit",
        "src/.git/config",
        ".github/workflows/check.yml",
        "package.json",
        "pnpm-lock.yaml",
        "vitest.config.ts",
        "Makefile",
        "README.md",
        "node_modules/vitest/index.js",
        "src/telemetry.ts",
        "src/Telemetry.ts",
        "tests/existing.test.ts",
        "tests/EXISTING.test.ts",
        "../outside.ts",
        "tests/../package.json",
        "/outside.ts",
        "src",
        "src/",
        "src/.npmrc",
        "src/key.pem",
        "src/search.ts/a.ts",
        "scripts/a.ts",
        "",
    ],
)
def test_protected_paths_are_not_written(box, path):
    result = box.call("write_file", {"path": path, "content": "changed"})
    assert result == {"ok": False, "error": "PATH_DENIED"}
    assert box.workspace.changed_files() == {}
    assert box.workspace.protected_changes() == []


def test_write_does_not_follow_links(box, tmp_path):
    (tmp_path / "outside.ts").write_text("original")
    (box.workspace.root / "src/link.ts").symlink_to(tmp_path / "outside.ts")
    (box.workspace.root / "tests/dir").symlink_to(tmp_path)
    for path in ("src/link.ts", "tests/dir/outside.ts"):
        assert box.call("write_file", {"path": path, "content": "x"})["error"] == "PATH_DENIED"
    assert (tmp_path / "outside.ts").read_text() == "original"


@pytest.mark.parametrize(
    ("arguments", "error"),
    [
        ({"path": "src/a.ts"}, "INVALID_ARGUMENTS"),
        ({"path": "src/a.ts", "content": 1}, "INVALID_ARGUMENTS"),
        ({"path": "src/a.ts", "content": "\ud800"}, "INVALID_ARGUMENTS"),
        ({"path": "src/a.ts", "content": "я" * 64_001}, "FILE_LIMIT"),
    ],
)
def test_invalid_writes(box, arguments, error):
    assert box.call("write_file", arguments) == {"ok": False, "error": error}
    assert box.workspace.changed_files() == {}


def test_write_limit_is_inclusive(box):
    assert box.call("write_file", {"path": "src/a.ts", "content": "я" * 64_000})["ok"]


def test_investigation_tools_cannot_write(box, event):
    readonly = ToolBox(box.workspace, event, 26_000)
    for name in ("write_file", "run_checks"):
        assert readonly.call(name, {"path": "src/a.ts", "content": ""})["error"] == "TOOL_DENIED"


def test_base_sources_restores_candidate(box):
    root = box.workspace.root
    for path, content in {
        "public/api.js": "new\n",
        "src/new.ts": "a\n",
        "tests/n.ts": "t\n",
    }.items():
        box.call("write_file", {"path": path, "content": content})
    candidate = box.workspace.changed_files()
    with box.workspace.base_sources():
        assert (root / "public/api.js").read_text() == APPLICATION["public/api.js"]
        assert not (root / "src/new.ts").exists()
        assert (root / "tests/n.ts").read_text() == "t\n"
    assert box.workspace.changed_files() == candidate


@pytest.mark.parametrize(
    "path",
    ["tests/existing.test.ts", "src/telemetry.ts", ".github/workflows/check.yml", ".git/config"],
)
def test_side_changes_of_protected_files_are_noticed(box, path):
    (box.workspace.root / path).write_text("changed by a running test")
    assert box.workspace.protected_changes() == [path]
    (box.workspace.root / path).unlink()
    assert box.workspace.protected_changes() == [path]


def vitest_report(tmp_path, *tests, status="failed", message="", **extra):
    suite = {
        "name": str(tmp_path / "tests/new.test.ts"),
        "status": status,
        "message": message,
        "assertionResults": [
            {"fullName": "t", "status": state, "failureMessages": [text]} for state, text in tests
        ],
    }
    path = tmp_path / "report.json"
    path.write_text(json.dumps({"testResults": [suite], **extra}))
    return read_report(path, {(tmp_path / "tests/new.test.ts").resolve()})


# Формы отчётов сняты с Vitest 5.1.0.
@pytest.mark.parametrize(
    ("tests", "options", "failed", "errors"),
    [
        ([("failed", "AssertionError: expected 1")], {}, 1, 0),
        ([("failed", "a"), ("passed", "")], {}, 1, 0),
        ([("passed", "")], {"status": "passed"}, 0, 0),
        ([], {"message": "Cannot find module '../src/nope.ts'"}, 0, 1),
        ([("skipped", "")], {"message": "beforeAll failed"}, 0, 1),
        ([("failed", "Error: Cannot find module '/src/zzz.ts'")], {}, 1, 1),
        ([("failed", "TypeError: (0 , __vite_ssr_import_0__.a) is not a function")], {}, 1, 1),
        ([("failed", "AssertionError")], {"numRuntimeErrorTestSuites": 1}, 1, 1),
    ],
)
def test_report_separates_failures_from_startup_errors(tmp_path, tests, options, failed, errors):
    result = vitest_report(tmp_path, *tests, **options)
    assert (result["failed"], result["errors"]) == (failed, errors)


def test_report_ignores_other_tests_and_requires_a_file(tmp_path):
    vitest_report(tmp_path, ("failed", "AssertionError"))
    assert read_report(tmp_path / "report.json", {tmp_path / "tests/other.test.ts"})["failed"] == 0
    assert read_report(tmp_path / "missing.json", set())["errors"] == 1
    for text in ("{", "[]", '{"testResults": [1]}'):
        (tmp_path / "broken.json").write_text(text)
        assert read_report(tmp_path / "broken.json", set())["errors"] == 1


def test_only_vitest_files_count_as_tests():
    assert is_test("tests/a/b.test.ts")
    assert not any(map(is_test, ("tests/helper.ts", "src/a.test.ts", "tests/a.test.js")))


def test_setup_failure_is_explained(event, monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(Path(shutil.which("git")).parent))
    monkeypatch.setattr("incident_agent.application.store_dir", lambda: tmp_path / "store")
    broken = {**APPLICATION, "package.json": "{"}
    result = run(repair_input(repository={"files": broken}))
    assert result["stop"] == "APPLICATION_SETUP_FAILED"
    assert result["detail"]
    assert "investigation" not in result


@needs_node
def test_repair_confirms_defect_on_base(store, fake_github, tmp_path):
    state_path = tmp_path / "state.json"
    unformatted = GOOD_TEST.replace('"', "'")
    value = repair_input(
        write("tests/search-url.test.ts", unformatted),
        CHECKS,
        github=fake_github.target(),
        statePath=str(state_path),
    )
    result = run(value)

    assert result["stop"] == "REGRESSION_REPRODUCED"
    assert result["baselineChecks"]["passed"] is True
    # Проверки видят файл, записанный предыдущим вызовом того же ответа, и новый тест падает.
    checks = result["repair"]["trace"][1]["result"]["data"]
    assert checks["passed"] is False
    assert "client search a reaches the server" in checks["output"]
    # Сохраняется содержимое с диска, после форматирования.
    assert result["changedFiles"] == {"tests/search-url.test.ts": GOOD_TEST}

    regression = result["regression"]
    assert regression["failedOnBase"] is True
    assert (regression["failedTests"], regression["runtimeErrors"]) == (2, 0)
    assert "AssertionError" in regression["output"]
    assert str(tmp_path) not in regression["output"]

    assert len(fake_github.issues) == 1
    state = json.loads(state_path.read_text())
    assert state["stage"] == "REGRESSION_REPRODUCED"
    assert state["publication"] == result["publication"]


@needs_node
def test_fix_is_removed_before_regression_check(store, fake_github):
    value = repair_input(
        write("public/api.js", FIXED_CLIENT),
        write("tests/search-url.test.ts", GOOD_TEST),
        CHECKS,
        github=fake_github.target(),
        dryRun=True,
    )
    result = run(value)
    # С исправлением все проверки зелёные, на исходной версии тот же тест падает.
    assert result["repair"]["trace"][2]["result"]["data"]["passed"] is True
    assert result["regression"]["failedOnBase"] is True
    assert result["changedFiles"] == {
        "public/api.js": FIXED_CLIENT,
        "tests/search-url.test.ts": GOOD_TEST,
    }
    assert result["stop"] == "DRY_RUN"
    assert fake_github.requests == []


@needs_node
@pytest.mark.parametrize(
    ("calls", "stop", "errors"),
    [
        ([READ_SOURCE], "NO_CHANGE", None),
        ([write("public/api.js", FIXED_CLIENT)], "REGRESSION_TEST_REQUIRED", None),
        ([write("tests/a.test.ts", ALWAYS_PASSES)], "REGRESSION_NOT_REPRODUCED", 0),
        (
            [write("tests/a.test.ts", 'import { a } from "../src/a.ts";\n\na();\n')],
            "REGRESSION_NOT_REPRODUCED",
            1,
        ),
        (
            [
                write(
                    "tests/a.test.ts",
                    'import { writeFileSync } from "node:fs";\n'
                    'import { expect, test } from "vitest";\n\n'
                    'test("a", () => {\n'
                    '  writeFileSync("tests/existing.test.ts", "");\n'
                    "  expect(1).toBe(2);\n});\n",
                )
            ],
            "PROTECTED_FILES_CHANGED",
            0,
        ),
    ],
)
def test_unconfirmed_regressions(store, calls, stop, errors):
    result = run(repair_input(*calls))
    assert result["stop"] == stop
    assert result.get("regression", {}).get("runtimeErrors") == errors


@needs_node
def test_broken_base_stops_before_model(store):
    broken = {**APPLICATION, "src/search.ts": "export const search = () => [];\n"}
    result = run(repair_input(repository={"files": broken}))
    assert result["stop"] == "BASE_CHECKS_FAILED"
    assert "existing.test.ts" in result["baselineChecks"]["output"]
    assert "investigation" not in result


@needs_node
def test_tools_operation_writes_and_checks(store):
    body = {"operation": "tools", "repository": {"files": APPLICATION}, "event": EVENT}
    calls = [write("src/extra.ts", "export const extra = 1;\n"), CHECKS]
    result = check({**body, "calls": calls})
    assert [item["ok"] for item in result["results"]] == [True, True]
    assert result["results"][1]["data"]["passed"] is True
    assert result["changedFiles"] == {"src/extra.ts": "export const extra = 1;\n"}


HANGING = 'import { test } from "vitest";\n\ntest("a", () => {\n  for (;;);\n});\n'


@needs_node
def test_hanging_test_is_stopped(store, event):
    with open_workspace(Repository(files=APPLICATION), event) as workspace:
        application = Application(workspace)
        application.install()
        workspace.write("tests/a.test.ts", HANGING.encode())
        result = application.run_checks(timeout=3)
    assert result["passed"] is False
    assert "превышен лимит" in result["output"]


@needs_node
def test_stage_limit_covers_running_checks(store):
    calls = [write("tests/a.test.ts", HANGING), CHECKS]
    started = time.monotonic()
    result = run(repair_input(*calls, config={**CONFIG, "timeoutMs": 3000}))
    assert result["stop"] == "TIME_BUDGET"
    assert time.monotonic() - started < 30


@needs_node
def test_terminated_agent_leaves_no_test_process(store, tmp_path):
    pid_file, input_path = tmp_path / "pid", tmp_path / "input.json"
    hanging = (
        'import { writeFileSync } from "node:fs";\nimport { test } from "vitest";\n\n'
        f'test("a", () => {{\n  writeFileSync("{pid_file}", String(process.pid));\n'
        "  for (;;);\n});\n"
    )
    value = repair_input(write("tests/a.test.ts", hanging), CHECKS)
    input_path.write_text(json.dumps(value))
    command = [sys.executable, "-c", "from incident_agent.cli import main; main()"]
    agent = subprocess.Popen([*command, "run", "--input", str(input_path)], cwd=ROOT)
    for _ in range(400):
        if pid_file.exists() and pid_file.read_text():
            break
        time.sleep(0.05)
    agent.terminate()
    assert agent.wait(15) != 0
    assert wait_until_dead(int(pid_file.read_text()))
    assert list((tmp_path / "var/work").iterdir()) == []


def test_model_call_budget_is_shared_between_stages(monkeypatch):
    monkeypatch.setattr(Application, "install", lambda *_: None)
    monkeypatch.setattr(Application, "run_checks", lambda *_: {"passed": True, "output": ""})
    result = run(repair_input(READ_EVENT, config={**CONFIG, "maxModelCalls": 3}))
    assert result["investigation"]["turns"] == 2
    assert (result["repair"]["turns"], result["stop"]) == (1, "MODEL_BUDGET")
