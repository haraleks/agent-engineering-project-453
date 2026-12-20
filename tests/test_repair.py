"""Запись файлов, проверки приложения и регрессионный тест.

Приложение здесь маленькое, но pnpm, Vitest, линтер и запуск сервера настоящие.
"""

import json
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
from .shop import (
    ALWAYS_PASSES,
    APPLICATION,
    FIXED_CLIENT,
    GOOD_TEST,
    OVERFITTED,
    ROOT,
    SEARCH,
    STORE,
    needs_node,
)
from .test_process import wait_until_dead


def write(path, content):
    return call("write_file", {"path": path, "content": content})


CHECKS = call("run_checks")
VERIFY = call("verify_app")
FIX = write("public/api.js", FIXED_CLIENT)
TEST = write("tests/search-url.test.ts", GOOD_TEST)
READ_SOURCE = call("read_file", {"path": "src/search.ts", "from": 1, "to": 5})
INVESTIGATION = (reply(READ_EVENT, READ_SOURCE), reply(report=make_report()))


@pytest.fixture
def store(monkeypatch):
    monkeypatch.setenv("APP_PNPM_STORE", str(STORE))


@pytest.fixture
def box(event):
    with open_workspace(Repository(files=APPLICATION), event) as workspace:
        yield ToolBox(workspace, event, 26_000, definitions=REPAIR_TOOLS)


def repair_input(*calls, rounds=(), **changes):
    return {
        "repository": {"files": APPLICATION},
        "event": EVENT,
        "model": scripted(
            *INVESTIGATION,
            reply(*calls),
            *(reply(*more) for more in rounds),
            reply(report=make_report()),
        ),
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
    for name in ("write_file", "run_checks", "verify_app"):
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
def test_candidate_is_improved_verified_and_published(store, fake_github, tmp_path):
    fake_github.load(APPLICATION)
    state_path = tmp_path / "state.json"
    unformatted = GOOD_TEST.replace('"', "'")
    value = repair_input(
        write("tests/search-url.test.ts", unformatted),
        write("src/search.ts", OVERFITTED),
        CHECKS,
        VERIFY,
        # Вторая попытка опирается на результаты первой.
        rounds=[[write("src/search.ts", SEARCH), FIX, CHECKS, VERIFY]],
        github=fake_github.target(),
        statePath=str(state_path),
    )
    result = run(value)

    assert result["stop"] == "PR_OPENED"
    assert result["baselineChecks"]["passed"] is True
    baseline = result["baseline"]
    assert (baseline["errors"], baseline["successes"]) == (3, 0)
    assert baseline["controlsPassed"] is True
    assert baseline["release"] == result["baseSha"]

    outcomes = {"run_checks": [], "verify_app": []}
    for entry in result["repair"]["trace"]:
        if entry["name"] in outcomes:
            outcomes[entry["name"]].append(entry["result"]["data"])
    assert [item["passed"] for item in outcomes["run_checks"]] == [False, True]
    assert "client search Блокнот reaches the server" in outcomes["run_checks"][0]["output"]
    assert "падают, как и нужно: 2" in outcomes["run_checks"][0]["output"]
    assert [item["passed"] for item in outcomes["verify_app"]] == [False, True]
    assert outcomes["verify_app"][0]["errors"] == 2
    assert outcomes["verify_app"][1]["release"] == f"{result['baseSha']}-dirty"

    # Сохраняется содержимое с диска, после форматирования.
    assert result["changedFiles"] == {
        "public/api.js": FIXED_CLIENT,
        "tests/search-url.test.ts": GOOD_TEST,
    }
    regression = result["regression"]
    assert regression["failedOnBase"] is True
    assert (regression["failedTests"], regression["runtimeErrors"]) == (2, 0)
    assert "AssertionError" in regression["output"]
    assert result["checks"]["passed"] is True
    assert "прошли 2 из 2" in result["checks"]["output"]

    verification = result["verification"]
    assert verification["passed"] is True
    assert verification["release"] == result["localCommitSha"] != result["baseSha"]
    assert result["patch"].count("diff --git") == 2
    assert FIXED_CLIENT.strip() in result["patch"]
    assert str(tmp_path) not in json.dumps(result)

    publication = result["publication"]
    issue, pull = fake_github.issues
    assert issue["title"] == make_report()["title"]
    assert publication["prNumber"] == pull["number"] == 2
    assert publication["treeSha"] == result["treeSha"]
    assert publication["commitSha"] == result["commitSha"] == fake_github.tip(pull["head"]["ref"])
    assert fake_github.git("rev-parse", f"{result['commitSha']}^{{tree}}") == result["treeSha"]
    assert publication["ciStatus"] == "success"
    for text in ("Closes #1", result["treeSha"], result["baseSha"]):
        assert text in pull["body"].splitlines()[0] or f"`{text}`" in pull["body"]

    state = json.loads(state_path.read_text())
    assert state["stage"] == "PR_OPENED"
    assert state["publication"] == publication

    # Повтор находит те же issue и PR, проверенное дерево не публикуется второй раз.
    repeated = run(value)
    assert repeated["publication"] == publication
    assert len(fake_github.issues) == 2


@needs_node
def test_without_github_result_stays_local(store):
    result = run(repair_input(FIX, TEST))
    assert result["stop"] == "VERIFIED_LOCAL"
    assert "publication" not in result


@needs_node
def test_dry_run_verifies_candidate_without_github(store, fake_github):
    result = run(repair_input(FIX, TEST, github=fake_github.target(), dryRun=True))
    assert result["stop"] == "DRY_RUN"
    assert result["verification"]["passed"] is True
    assert fake_github.requests == []


# Падает только при исходном клиенте, а на исправленном коде проверку обходит.
EVASIVE = GOOD_TEST.replace("test.each(", 'test.skipIf(searchUrl("a").includes("?q=")).each(')
WRITES_SOURCES = GOOD_TEST.replace(
    "  expect(found)", '  writeFileSync("src/search.ts", "");\n  expect(found)'
).replace("import { expect", 'import { writeFileSync } from "node:fs";\nimport { expect')


@needs_node
@pytest.mark.parametrize(
    ("calls", "stop", "reason"),
    [
        ([TEST], "CHECKS_FAILED", "упали 2"),
        ([FIX, write("tests/a.test.ts", EVASIVE)], "CHECKS_FAILED", "пропущены 2"),
        (
            [FIX, TEST, write("src/extra.ts", 'export const extra: number = "text";\n')],
            "CHECKS_FAILED",
            "TS2322",
        ),
        ([FIX, TEST, write("src/extra.ts", "export const = 1;\n")], "CHECKS_FAILED", "extra.ts"),
        ([FIX, write("tests/a.test.ts", WRITES_SOURCES)], "CHECKS_FAILED", "src/search.ts"),
    ],
)
def test_rejected_candidates(store, calls, stop, reason):
    result = run(repair_input(*calls))
    assert result["regression"]["failedOnBase"] is True
    assert result["stop"] == stop
    assert reason in result.get("detail", "") + result["checks"]["output"]
    assert "localCommitSha" not in result


@needs_node
def test_green_checks_do_not_replace_verification(store, tmp_path):
    weak = GOOD_TEST.replace('["Книга", "Блокнот"]', '["Книга"]')
    candidate = (write("src/search.ts", OVERFITTED), write("tests/a.test.ts", weak))
    result = run(repair_input(*candidate, CHECKS))
    assert result["repair"]["trace"][-1]["result"]["data"]["passed"] is True
    assert result["checks"]["passed"] is True
    assert result["stop"] == "VERIFICATION_FAILED"
    assert result["verification"]["errors"] == 2

    # После неудачи остаются журнал и полный результат.
    (directory,) = (tmp_path / "var/runs").iterdir()
    assert json.loads((directory / "result.json").read_text()) == result
    journal = [json.loads(line) for line in (directory / "journal.jsonl").open()]
    assert journal[-1]["stop"] == "VERIFICATION_FAILED"
    assert [item["passed"] for item in journal if item["action"] == "verification"] == [False]


@needs_node
def test_exhausted_budget_keeps_last_candidate(store):
    value = repair_input(TEST, VERIFY, rounds=[[VERIFY], [VERIFY], [VERIFY]])
    value["config"] = {**CONFIG, "maxToolCalls": 3}
    result = run(value)
    assert result["stop"] == "TOOL_BUDGET"
    assert list(result["changedFiles"]) == ["tests/search-url.test.ts"]
    assert "regression" not in result


@needs_node
@pytest.mark.parametrize(
    ("changes", "stop"),
    [
        ({"public/api.js": FIXED_CLIENT}, "ALREADY_FIXED"),
        ({"src/search.ts": SEARCH.replace("id: 2", "ident: 2")}, "BASE_CHECKS_FAILED"),
    ],
)
def test_base_behavior_is_checked_before_model(store, changes, stop):
    result = run(repair_input(repository={"files": {**APPLICATION, **changes}}))
    assert result["stop"] == stop
    assert result["baselineChecks"]["passed"] is True
    assert "investigation" not in result


@needs_node
@pytest.mark.parametrize(
    ("calls", "stop", "errors"),
    [
        ([READ_SOURCE], "NO_CHANGE", None),
        ([FIX], "REGRESSION_TEST_REQUIRED", None),
        ([FIX, write("tests/a.test.ts", ALWAYS_PASSES)], "REGRESSION_NOT_REPRODUCED", 0),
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
    weak = write("tests/a.test.ts", ALWAYS_PASSES)
    calls = [write("src/extra.ts", "export const extra = 1;\n"), CHECKS, weak, CHECKS, VERIFY]
    result = check({**body, "calls": calls})
    assert [item["ok"] for item in result["results"]] == [True] * 5
    assert result["results"][1]["data"]["passed"] is True
    # passed относится к тестам и линтеру, о бесполезном новом тесте говорит вывод.
    assert result["results"][3]["data"]["passed"] is True
    assert "ДЕФЕКТ НЕ ПОДТВЕРЖДЁН" in result["results"][3]["data"]["output"]
    data, (evidence,) = result["results"][4]["data"], result["results"][4]["evidence"]
    assert (data["errors"], data["controlsPassed"]) == (3, True)
    assert evidence == {
        "id": f"verification:{data['runId']}",
        "kind": "verification",
        "value": data,
    }
    assert set(result["changedFiles"]) == {"src/extra.ts", "tests/a.test.ts"}


def test_verify_app_supports_only_known_routes(box):
    box.event["tags"]["route"] = "/api/other"
    assert box.call("verify_app", {}) == {"ok": False, "error": "UNSUPPORTED_ROUTE"}


def test_commit_contains_only_the_candidate(box):
    root = box.workspace.root

    def git(*arguments):
        command = ["git", *arguments]
        return subprocess.run(command, cwd=root, capture_output=True, text=True).stdout

    # Запущенный тест мог подготовить чужой файл и хук.
    (root / "README.md").write_text("staged by a test")
    git("add", "README.md")
    hook = root / ".git/hooks/post-index-change"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\ntouch hooked\n")
    hook.chmod(0o755)
    for path in ("src/new.ts", "src/[a]*.ts"):
        box.call("write_file", {"path": path, "content": "export {};\n"})

    commit = box.workspace.commit("Fix incident")
    changed = git("diff", "--name-only", box.workspace.base_sha, commit["commit"]).splitlines()
    assert changed == ["src/[a]*.ts", "src/new.ts"]
    assert git("rev-parse", f"{commit['commit']}^{{tree}}").strip() == commit["tree"]
    assert git("rev-parse", "HEAD").strip() == box.workspace.base_sha
    assert commit["patch"].endswith("+export {};\n")
    assert not (root / "hooked").exists()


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
    monkeypatch.setattr("incident_agent.workflow._check_base", lambda *_: None)
    result = run(repair_input(READ_EVENT, config={**CONFIG, "maxModelCalls": 3}))
    assert result["investigation"]["turns"] == 2
    assert (result["repair"]["turns"], result["stop"]) == (1, "MODEL_BUDGET")
