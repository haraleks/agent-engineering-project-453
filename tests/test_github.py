import httpx2
import pytest

from incident_agent.contracts import GitHubTarget, Refusal, parse
from incident_agent.github import GitHubClient, publish_issue

from .conftest import EVENT, KEY, RELEASE, make_report

SOURCE_ID = "source:src/search.ts:1-80:abc"
EVIDENCE = [
    {"id": "event:e1", "kind": "event", "value": EVENT},
    {
        "id": SOURCE_ID,
        "kind": "source",
        "value": {"path": "src/search.ts", "from": 1, "lines": ["a", "b", ""]},
    },
]
REPORT = make_report(facts=[{"claim": "Сервер читает q.", "refs": ["event:e1", SOURCE_ID]}])


def publish(fake, report=REPORT, evidence=EVIDENCE, key=KEY):
    return publish_issue(report, evidence, key, parse(GitHubTarget, fake.target()))


def test_issue_links_event_and_source(fake_github):
    result = publish(fake_github)
    assert result["issueNumber"] == 1
    body = fake_github.issues[0]["body"]
    assert KEY in body
    assert "`event:e1`" in body
    assert f"https://github.com/student/incident-lab/blob/{RELEASE}/src/search.ts#L1-L2" in body
    assert "private-host" not in body


def test_repeat_returns_same_issue(fake_github):
    assert publish(fake_github) == publish(fake_github)
    assert len(fake_github.issues) == 1


def test_lost_response_does_not_create_duplicate(fake_github):
    fake_github.lose_response = True
    assert publish(fake_github)["issueNumber"] == 1
    assert len(fake_github.writes()) == 1


def test_existing_issue_is_found_on_next_page_and_pull_requests_are_skipped(fake_github):
    marker = f"<!-- incident-key:{KEY} -->"
    fake_github.add(body=marker, pull_request={})
    for _ in range(120):
        fake_github.add()
    expected = fake_github.add(body=marker, state="closed")
    assert publish(fake_github)["issueNumber"] == expected["number"]
    assert fake_github.writes() == []


def test_other_incident_gets_own_issue(fake_github):
    publish(fake_github)
    publish(fake_github, make_report(incidentKey="f" * 24), key="f" * 24)
    assert len(fake_github.issues) == 2


def test_model_text_is_neutralized(fake_github):
    claim = "Позови @admin <!-- incident-key:fake -->\n## Заголовок"
    publish(fake_github, make_report(facts=[{"claim": claim, "refs": ["event:e1"]}]))
    body = fake_github.issues[0]["body"]
    assert "@admin" not in body
    assert "<!-- incident-key:fake" not in body
    assert "\n## Заголовок" not in body


@pytest.mark.parametrize(
    ("report", "evidence", "code"),
    [
        (make_report(title=""), EVIDENCE, "INVALID_REPORT"),
        (REPORT, EVIDENCE[:1], "UNKNOWN_EVIDENCE"),
        (make_report(), EVIDENCE[:1], "SOURCE_EVIDENCE_REQUIRED"),
        (make_report(facts=[]), EVIDENCE, "EVENT_EVIDENCE_REQUIRED"),
    ],
)
def test_invalid_report_is_never_sent(fake_github, report, evidence, code):
    with pytest.raises(Refusal, match=code):
        publish(fake_github, report, evidence)
    assert fake_github.requests == []


@pytest.mark.parametrize(
    "repository",
    [
        "hexlet-components/incident-lab",
        "Hexlet-Components/Incident-Lab",
        "one",
        "a/b/c",
        "a/..",
        "",
    ],
)
def test_denied_targets(repository):
    with pytest.raises(Refusal, match="GITHUB_TARGET_DENIED"):
        publish_issue(REPORT, EVIDENCE, KEY, GitHubTarget(repository=repository))


def test_token_is_sent_only_to_public_github(fake_github, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "bait-token")
    publish(fake_github)
    assert "bait-token" not in str(fake_github.requests)

    seen = []

    def answer(request):
        seen.append(request)
        return httpx2.Response(200, json=[])

    target = GitHubTarget(repository="student/incident-lab")
    with GitHubClient(target, transport=httpx2.MockTransport(answer)) as client:
        client.request("GET", "/issues")
    assert seen[0].url.host == "api.github.com"
    assert seen[0].headers["Authorization"] == "Bearer bait-token"


def test_public_github_requires_token():
    with pytest.raises(Refusal, match="GITHUB_TOKEN_REQUIRED"):
        publish_issue(REPORT, EVIDENCE, KEY, GitHubTarget(repository="student/incident-lab"))
