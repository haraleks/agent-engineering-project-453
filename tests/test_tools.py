import subprocess

import pytest

from incident_agent.contracts import Refusal, Repository
from incident_agent.tools import ToolBox
from incident_agent.workspace import open_workspace, var_dir

from .conftest import FILES


@pytest.fixture
def box(event):
    with open_workspace(Repository(files=FILES), event) as workspace:
        yield ToolBox(workspace, event, 26_000)


def read(box, path, first=None, last=None):
    arguments = {"path": path, "from": first, "to": last}
    return box.call("read_file", arguments)


def test_read_event_returns_event_with_evidence(box, event):
    result = box.call("read_event", {})
    assert result["data"] == event
    assert result["evidence"] == [{"id": "event:e1", "kind": "event", "value": event}]


def test_read_file_uses_requested_range_in_evidence(box):
    result = read(box, "src/search.ts")
    [evidence] = result["evidence"]
    assert evidence["id"].startswith("source:src/search.ts:1-80:")
    assert evidence["value"] == result["data"]
    assert result["data"]["lines"] == [*FILES["src/search.ts"].splitlines(), ""]


def test_source_id_is_stable_between_copies_and_tracks_content(event):
    def identifier(content):
        with open_workspace(Repository(files={"src/a.ts": content}), event) as workspace:
            return read(ToolBox(workspace, event, 26_000), "src/a.ts")["evidence"][0]["id"]

    assert identifier("a\n") == identifier("a\n")
    assert identifier("a\n") != identifier("b\n")


def test_range_limit_is_eighty_lines(box):
    assert len(read(box, "src/long.ts", 11, 90)["data"]["lines"]) == 80
    assert read(box, "src/long.ts", 11, 91) == {"ok": False, "error": "LINE_LIMIT"}
    assert read(box, "src/long.ts", 11)["data"]["lines"][-1] == "line 90"


@pytest.mark.parametrize(
    "path",
    [
        "../secret",
        "src/../secret.txt",
        "/etc/passwd",
        "secret.txt",
        ".env",
        "src/.env",
        "src/.ENV",
        "src/.env.local",
        ".git/config",
        "src/.GIT/config",
        "src/node_modules/a.js",
        "src/.npmrc",
        "src/.gitignore",
        "tests/.private/a.ts",
        "src/server.pem",
        "src/Server.KEY",
        "tests/id_rsa",
        ".github/workflows/check.yml",
        "src\\search.ts",
        "src//search.ts",
        "src",
        "",
    ],
)
def test_forbidden_paths(box, path):
    assert read(box, path) == {"ok": False, "error": "PATH_DENIED"}
    assert box.evidence == {}


def test_symlinks_are_rejected(box, tmp_path):
    (tmp_path / "outside.ts").write_text("secret")
    (box.workspace.root / "src/link.ts").symlink_to(tmp_path / "outside.ts")
    (box.workspace.root / "src/dir").symlink_to(tmp_path)
    assert read(box, "src/link.ts")["error"] == "PATH_DENIED"
    assert read(box, "src/dir/outside.ts")["error"] == "PATH_DENIED"


def test_unreadable_content(box):
    root = box.workspace.root
    (root / "src/big.ts").write_bytes(b"a" * 128_001)
    (root / "src/binary.ts").write_bytes(b"\xff\xfe")
    assert read(box, "src/big.ts")["error"] == "FILE_LIMIT"
    assert read(box, "src/binary.ts")["error"] == "FILE_NOT_TEXT"
    assert read(box, "src/missing.ts")["error"] == "FILE_NOT_FOUND"
    assert read(box, "src/search.ts", 50, 60)["error"] == "RANGE_OUT_OF_FILE"
    assert read(box, "src/search.ts", 5, 2)["error"] == "INVALID_ARGUMENTS"
    assert read(box, "src/search.ts", 0, 2)["error"] == "INVALID_ARGUMENTS"
    assert box.evidence == {}


def test_output_limit_replaces_result_and_gives_no_evidence(box):
    box.output_bytes = 200
    result = read(box, "src/long.ts")
    assert result == {
        "ok": False,
        "error": "OUTPUT_LIMIT: request a narrower range",
        "truncated": True,
    }
    assert box.trace[0]["result"] == result
    assert box.evidence == {}


def test_unknown_tool_is_denied(box):
    assert box.call("write_file", {"path": "src/a.ts"}) == {"ok": False, "error": "TOOL_DENIED"}


@pytest.mark.parametrize("path", ["../a", "/a", ".git/hooks/x", ".env", "node_modules/a.js"])
def test_forbidden_repository_files(event, path):
    with (
        pytest.raises(Refusal, match="PATH_DENIED"),
        open_workspace(Repository(files={path: "x"}), event),
    ):
        pass


@pytest.fixture
def application(tmp_path, event):
    """Локальный Git-репозиторий приложения, релиз события равен его вершине."""
    path = tmp_path / "application"
    (path / "src").mkdir(parents=True)
    (path / "src/search.ts").write_text(FILES["src/search.ts"])
    git = ["git", "-C", str(path), "-c", "user.name=t", "-c", "user.email=t@localhost"]
    for arguments in (["init", "-q"], ["add", "."], ["commit", "-qm", "base"]):
        subprocess.run([*git, *arguments], check=True)
    head = subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True)
    event["release"] = head.stdout.strip()
    return path


def test_url_repository_is_cloned_at_release_and_removed(application, event):
    repository = Repository(url=str(application), ref=event["release"])
    with open_workspace(repository, event) as workspace:
        assert workspace.base_sha == event["release"]
        assert (workspace.root / "src/search.ts").is_file()
    assert list((var_dir() / "work").iterdir()) == []


def test_git_process_does_not_receive_keys(application, event, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "bait-token")
    seen = []
    original = subprocess.run

    def spy(*args, **kwargs):
        seen.append(kwargs["env"])
        return original(*args, **kwargs)

    monkeypatch.setattr(subprocess, "run", spy)
    with open_workspace(Repository(url=str(application)), event):
        pass
    assert seen
    assert "bait-token" not in str(seen)


@pytest.mark.parametrize("mode", ["url", "files"])
def test_ref_must_match_release(event, mode):
    source = {"url": "https://example.invalid/a"} if mode == "url" else {"files": FILES}
    repository = Repository(ref="a" * 40, **source)
    with pytest.raises(Refusal, match="SOURCE_REF_MISMATCH"), open_workspace(repository, event):
        pass


def test_list_files_matches_what_read_file_allows(event, tmp_path):
    hidden = ["secret.txt", ".gitignore", ".github/a.yml", "src/.npmrc", "src/key.pem", "docs/a.md"]
    visible = ["README.md", "package.json", "public/api.js", "src/a/b.ts", "src/z.ts", "tests/a.ts"]
    files = dict.fromkeys([*hidden, *reversed(visible)], "x\n")
    with open_workspace(Repository(files=files), event) as workspace:
        (tmp_path / "outside.ts").write_text("secret")
        (workspace.root / "src/link.ts").symlink_to(tmp_path / "outside.ts")
        (workspace.root / "src/dir").symlink_to(tmp_path)
        box = ToolBox(workspace, event, 26_000)
        # Список не даёт свидетельств: имя файла ничего не доказывает.
        assert box.call("list_files", {}) == {"ok": True, "data": visible}
        assert box.evidence == {}
        assert all(read(box, path)["ok"] for path in visible)
        assert not any(read(box, path)["ok"] for path in hidden)


def test_list_files_ignores_linked_root(event, tmp_path):
    with open_workspace(Repository(files={"src/a.ts": "x"}), event) as workspace:
        (tmp_path / "outside.ts").write_text("secret")
        (workspace.root / "public").symlink_to(tmp_path)
        assert ToolBox(workspace, event, 26_000).call("list_files", {})["data"] == ["src/a.ts"]
