"""Публикация проверенного дерева и чтение CI: дубли, потерянные ответы, чужие изменения."""

import json
import re

import httpx2
import pytest

from incident_agent import ci
from incident_agent.cli import main
from incident_agent.contracts import GitHubTarget, Refusal, Repository, parse
from incident_agent.github import GitHubClient
from incident_agent.journal import Journal
from incident_agent.publication import (
    RISKS,
    SCOPES,
    branch_name,
    check_publication,
    commit_message,
    publish_pull,
    subject,
)
from incident_agent.verify import TARGETS
from incident_agent.workflow import run
from incident_agent.workspace import open_workspace

from .conftest import EVENT, KEY, make_report
from .shop import APPLICATION, FIXED_CLIENT, GOOD_TEST

BRANCH = branch_name(KEY)
ROUTE = "/api/search"
FIXED = {"public/api.js": FIXED_CLIENT, "tests/[a] тест.test.ts": GOOD_TEST}


def candidate(changes=None, action="Согласовано имя параметра.", base=None):
    """Результат проверенного кандидата: файлы и SHA настоящие, исходы проверок условные."""
    files = changes or FIXED
    with open_workspace(Repository(files=base or APPLICATION), EVENT) as workspace:
        for path, content in files.items():
            workspace.write(path, content.encode())
        commit = workspace.commit(commit_message(ROUTE, KEY, workspace.base_sha))
        result = {
            "baseSha": workspace.base_sha,
            "localCommitSha": commit["commit"],
            "treeSha": commit["tree"],
            "changedFiles": files,
            "investigation": {"report": make_report()},
            "repair": {"report": make_report(action=action)},
            "baseline": {"errors": 3, "successes": 0},
            "verification": {"errors": 0, "successes": 3},
            "regression": {"tests": ["tests/a.test.ts"], "failedTests": 2},
            "publication": {"issueNumber": 1},
        }
        return result, commit["files"]


@pytest.fixture
def repository(fake_github):
    fake_github.load(APPLICATION)
    fake_github.add(title="issue")
    return fake_github


def publish(fake, prepared=None):
    result, files = prepared or candidate()
    target = parse(GitHubTarget, fake.target())
    with GitHubClient(target) as client:
        return publish_pull(client, target, KEY, ROUTE, result, files)


def written(fake, method, path):
    return [item for item in fake.writes() if (item["method"], item["path"]) == (method, path)]


def test_published_tree_equals_checked_tree(repository):
    result, files = candidate()
    publication = publish(repository, (result, files))
    commit_sha = publication["commitSha"]
    assert repository.tip(BRANCH) == commit_sha != result["localCommitSha"]
    assert repository.git("rev-parse", f"{commit_sha}^{{tree}}") == result["treeSha"]
    assert repository.git("rev-parse", f"{commit_sha}^") == repository.base
    assert repository.tip("main") == repository.base

    [pull] = repository.pulls
    body = pull["body"]
    assert body.startswith("Closes #1\n")
    for heading in (
        "Причина",
        "Изменение поведения",
        "Воспроизведение на исходной версии",
        "Результаты проверок",
        "Риски",
        "Границы проверки",
        "Как отменить изменение",
    ):
        assert f"\n## {heading}\n" in body
    for sha in (result["baseSha"], result["treeSha"], result["localCommitSha"], commit_sha):
        assert sha in body


def test_repeat_changes_nothing(repository):
    first = publish(repository)
    before = len(repository.writes())
    assert publish(repository) == first
    assert len(repository.pulls) == 1
    # Дерево без ссылки из ветки никому не видно, остальное уже на месте.
    assert [item["path"] for item in repository.writes()[before:]] == ["/git/trees"]


def test_another_fix_updates_same_branch_and_pull(repository):
    first = publish(repository)
    changed = candidate({"public/api.js": f"// v2\n{FIXED_CLIENT}"})
    second = publish(repository, changed)
    assert second["prNumber"] == first["prNumber"]
    assert second["commitSha"] != first["commitSha"]
    assert repository.git("rev-parse", f"{second['commitSha']}^@") == first["commitSha"]
    [pull] = repository.pulls
    assert changed[0]["treeSha"] in pull["body"]
    assert first["treeSha"] not in pull["body"]


def test_new_base_becomes_second_parent(repository):
    first = publish(repository)
    files = {**APPLICATION, "README.md": "new\n"}
    tree = repository._tree(
        {"tree": [{"path": path, "content": content} for path, content in files.items()]}
    )
    repository.base = repository.git("commit-tree", tree["sha"], "-p", "main", "-m", "chore: x")
    second = publish(repository, candidate(base=files))
    parents = repository.git("rev-parse", f"{second['commitSha']}^@").splitlines()
    assert parents == [first["commitSha"], repository.base]
    assert len(repository.pulls) == 1


@pytest.mark.parametrize("trouble", ["faults", "outages"])
@pytest.mark.parametrize(
    "operation",
    [
        "POST /git/trees",
        "POST /git/commits",
        "POST /git/refs",
        "POST /pulls",
        f"GET /git/ref/heads/{BRANCH}",
        "GET /pulls",
    ],
)
def test_lost_response_leaves_one_pull(repository, trouble, operation):
    getattr(repository, trouble)[operation] = 1
    publication = publish(repository)
    assert repository.tip(BRANCH) == publication["commitSha"]
    assert [pull["number"] for pull in repository.pulls] == [publication["prNumber"]]
    assert publish(repository) == publication


@pytest.mark.parametrize("trouble", ["faults", "outages"])
@pytest.mark.parametrize("operation", [f"PATCH /git/refs/heads/{BRANCH}", "PATCH /pulls/2"])
def test_lost_update_is_confirmed(repository, trouble, operation):
    publish(repository)
    getattr(repository, trouble)[operation] = 1
    changed = candidate({"public/api.js": f"// v2\n{FIXED_CLIENT}"})
    publication = publish(repository, changed)
    assert repository.tip(BRANCH) == publication["commitSha"]
    assert changed[0]["treeSha"] in repository.pulls[0]["body"]


def test_unavailable_github_is_reported(repository):
    repository.outages["POST /pulls"] = 9
    with pytest.raises(Refusal, match="GITHUB_UNAVAILABLE"):
        publish(repository)
    repository.outages.clear()
    assert publish(repository)["commitSha"] == repository.tip(BRANCH)


def test_foreign_commits_in_branch_are_not_overwritten(repository):
    first = publish(repository)
    tree = repository.git("rev-parse", "main^{tree}")
    manual = repository.git("commit-tree", tree, "-p", first["commitSha"], "-m", "fix: manual")
    repository.git("update-ref", f"refs/heads/{BRANCH}", manual)
    with pytest.raises(Refusal, match="BRANCH_CONFLICT"):
        publish(repository)
    assert repository.tip(BRANCH) == manual


def test_branch_moved_during_publication_is_a_conflict(repository):
    repository.statuses["POST /git/refs"] = 422
    with pytest.raises(Refusal, match="BRANCH_CONFLICT"):
        publish(repository)
    assert repository.pulls == []


def test_closed_pull_is_left_to_human(repository):
    publish(repository)
    [pull] = repository.pulls
    pull["state"] = "closed"
    before = len(repository.writes())
    with pytest.raises(Refusal, match="PR_CLOSED"):
        publish(repository)
    assert len(repository.writes()) == before

    pull["merged_at"] = "2026-12-20T00:00:00Z"
    assert publish(repository)["prNumber"] == 3


def test_different_tree_is_not_published(repository):
    result, files = candidate()
    files[0]["content"] += "// подмена\n"
    with pytest.raises(Refusal, match="TREE_MISMATCH"):
        publish(repository, (result, files))
    assert repository.tip(BRANCH) is None
    assert repository.pulls == []


def test_model_text_cannot_close_other_issues(repository):
    action = (
        "Fixes #3, closes student/incident-lab#3, resolves GH-3 и "
        "fixes https://github.com/student/incident-lab/issues/3 @admin\n## Риски\n" + "ы" * 9_000
    )
    publish(repository, candidate(action=action))
    body = repository.pulls[0]["body"]
    assert re.findall(r"(?:#|GH-|issues/)\d+", body) == ["#1"]
    assert "@admin" not in body
    assert body.count("\n## Риски\n") == 1
    assert len(body) < 8_000


def test_subject_fits_commitlint():
    assert set(SCOPES) == set(RISKS) == set(TARGETS)
    for route in TARGETS:
        assert len(subject(route, KEY)) <= 100
        assert re.match(r"fix\([a-z]+\): [а-я]", subject(route, KEY))


def test_obstacles_are_found_before_model(repository):
    target = parse(GitHubTarget, repository.target())
    with GitHubClient(target) as client:
        check_publication(client, target, KEY, repository.base)
        assert repository.writes() == []
        repository.statuses[f"GET /git/commits/{'a' * 40}"] = 404
        with pytest.raises(Refusal, match="BASE_NOT_PUBLISHED"):
            check_publication(client, target, KEY, "a" * 40)
        publish(repository)
        repository.pulls[0]["state"] = "closed"
        with pytest.raises(Refusal, match="PR_CLOSED"):
            check_publication(client, target, KEY, repository.base)


@pytest.mark.parametrize(
    ("denied", "right"),
    [("/git/blobs", "Contents"), ("/pulls", "Pull requests"), (None, None)],
)
def test_token_rights_are_tried_before_model(monkeypatch, denied, right):
    monkeypatch.setenv("GITHUB_TOKEN", "bait-token")

    def answer(request):
        path = request.url.path.removeprefix("/repos/student/incident-lab")
        if request.method == "GET":
            return httpx2.Response(200, json=[] if path == "/pulls" else {"tree": {"sha": "t"}})
        return httpx2.Response(403 if path == denied else 422 if path == "/pulls" else 201, json={})

    target = GitHubTarget(repository="student/incident-lab")
    with GitHubClient(target, transport=httpx2.MockTransport(answer)) as client:
        if denied is None:
            check_publication(client, target, KEY, "a" * 40)
            return
        with pytest.raises(Refusal, match=f"GITHUB_PERMISSION_REQUIRED.*{right}") as refusal:
            check_publication(client, target, KEY, "a" * 40)
    assert "bait-token" not in str(refusal.value)


# Фаза ci


def check_run(name="check", conclusion="success", status="completed"):
    return {"name": name, "status": status, "conclusion": conclusion}


RUNNING = check_run(status="in_progress", conclusion=None)


@pytest.fixture
def ci_input(repository, tmp_path):
    publication = publish(repository)
    state = {
        "repository": "student/incident-lab",
        "incidentKey": KEY,
        "release": EVENT["release"],
        "stage": "CI_PENDING",
        "baseSha": publication["baseSha"],
        "publication": {"issueNumber": 1, **publication, "ciStatus": "pending"},
    }
    (tmp_path / "state.json").write_text(json.dumps(state))
    repository.requests.clear()
    return {
        "phase": "ci",
        "repository": {"files": APPLICATION},
        "event": EVENT,
        "github": repository.target(ciTimeoutMs=0),
        "statePath": str(tmp_path / "state.json"),
    }


@pytest.mark.parametrize(
    ("runs", "stop", "url"),
    [
        ([check_run()], "PR_OPENED", "https://ci/check"),
        ([check_run(), check_run("lint", "skipped")], "PR_OPENED", "https://ci/check"),
        ([check_run(conclusion="failure")], "CI_FAILED", "https://ci/check"),
        ([check_run(), check_run("lint", "failure")], "CI_FAILED", "https://ci/lint"),
        ([RUNNING, check_run("lint", "timed_out")], "CI_FAILED", "https://ci/lint"),
        ([RUNNING], "CI_PENDING", "https://ci/check"),
        ([check_run("lint")], "CI_PENDING", "/pull/2/checks"),
        ([], "CI_PENDING", "/pull/2/checks"),
    ],
)
def test_ci_outcomes(repository, ci_input, tmp_path, runs, stop, url):
    repository.check_runs = runs
    # Вход тот же, что у repair, но платная модель и её ключ фазе ci не нужны.
    result = run({**ci_input, "model": {"provider": "anthropic", "id": "claude-opus-5-5"}})
    assert result["stop"] == stop
    assert (result["mode"], result["model"]) == (None, None)
    publication = result["publication"]
    assert publication["ciUrl"].endswith(url)
    assert [item["name"] for item in publication["ciChecks"]] == [item["name"] for item in runs]

    state = json.loads((tmp_path / "state.json").read_text())
    assert (state["stage"], state["publication"]) == (stop, publication)
    # Только чтение CI именно опубликованного коммита.
    path = f"/commits/{repository.tip(BRANCH)}/check-runs"
    assert [(item["method"], item["path"]) for item in repository.requests] == [("GET", path)]


def test_ci_is_awaited_until_finished(repository, ci_input, monkeypatch):
    ci_input["github"]["ciTimeoutMs"] = 5_000
    repository.check_runs = [RUNNING]

    def finish(_):
        repository.check_runs = [check_run()]

    monkeypatch.setattr(ci.time, "sleep", finish)
    assert run(ci_input)["stop"] == "PR_OPENED"
    assert len(repository.requests) == 2


@pytest.mark.parametrize("status", [403, 503])
def test_unavailable_ci_can_be_read_later(repository, ci_input, status):
    path = f"GET /commits/{repository.tip(BRANCH)}/check-runs"
    repository.statuses[path] = status
    result = run(ci_input)
    assert result["stop"] == "CI_PENDING"
    assert result["publication"]["ciDetail"]
    assert result["publication"]["prUrl"]

    repository.statuses.clear()
    result = run(ci_input)
    assert result["stop"] == "PR_OPENED"
    assert "ciDetail" not in result["publication"]


@pytest.mark.parametrize(
    ("change", "stop"),
    [
        ({"statePath": None}, "STATE_PR_REQUIRED"),
        ({"statePath": "missing.json"}, "STATE_PR_REQUIRED"),
        ({"event": {**EVENT, "release": "c" * 40}}, "STATE_INPUT_MISMATCH"),
    ],
)
def test_ci_requires_published_pull(repository, ci_input, tmp_path, monkeypatch, change, stop):
    monkeypatch.chdir(tmp_path)
    assert run({**ci_input, **change})["stop"] == stop
    assert repository.requests == []


def test_dry_run_ci_keeps_state(ci_input, tmp_path):
    before = (tmp_path / "state.json").read_text()
    assert run({**ci_input, "dryRun": True})["stop"] == "PR_OPENED"
    assert (tmp_path / "state.json").read_text() == before


@pytest.mark.parametrize(("conclusion", "code"), [("success", 0), ("failure", 1), (None, 2)])
def test_exit_codes(repository, ci_input, tmp_path, monkeypatch, capsys, conclusion, code):
    repository.check_runs = [check_run(conclusion=conclusion) if conclusion else RUNNING]
    (tmp_path / "in.json").write_text(json.dumps({**ci_input, "phase": "repair"}))
    arguments = ["incident-agent", "run", "--phase", "ci", "--input", str(tmp_path / "in.json")]
    monkeypatch.setattr("sys.argv", arguments)
    with pytest.raises(SystemExit) as finished:
        main()
    assert finished.value.code == code
    assert json.loads(capsys.readouterr().out)["phase"] == "ci"


def test_journal_records_ci(repository, ci_input, tmp_path):
    result = run(ci_input)
    journal = Journal("other").directory.parent / result["runId"] / "journal.jsonl"
    actions = [json.loads(line)["action"] for line in journal.open()]
    assert actions == ["start", "github", "ci", "finish"]
