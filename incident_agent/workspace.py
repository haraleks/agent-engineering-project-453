"""Отдельная Git-копия приложения для одного запуска."""

import os
import re
import shutil
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from .contracts import Refusal, Repository

GIT_TIMEOUT_SECONDS = 120


def var_dir() -> Path:
    return Path(os.environ.get("AGENT_VAR_DIR", "var")).resolve()


def safe_parts(path: str) -> tuple[str, ...] | None:
    """Части относительного пути или None, если путь ведёт наружу или к служебным файлам."""
    if not path or "\\" in path or "\0" in path or path.startswith("/"):
        return None
    parts = tuple(path.split("/"))
    for part in parts:
        # Файловая система macOS не различает регистр, поэтому .GIT и .git это один каталог.
        name = part.casefold()
        if name in {"", ".", "..", ".git", "node_modules", ".env"} or name.startswith(".env."):
            return None
    return parts


def _git(directory: Path, *arguments: str) -> str:
    # Окружение собирается заново: ключи модели и GitHub дочерним процессам не передаются.
    environment = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(directory),
        "LANG": "C.UTF-8",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ALLOW_PROTOCOL": "https:http:file",
        "GIT_AUTHOR_NAME": "incident-agent",
        "GIT_AUTHOR_EMAIL": "incident-agent@localhost",
        "GIT_COMMITTER_NAME": "incident-agent",
        "GIT_COMMITTER_EMAIL": "incident-agent@localhost",
        # Постоянная дата: одинаковые файлы дают одинаковый baseSha в каждом запуске.
        "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
        "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
    }
    try:
        result = subprocess.run(
            ["git", *arguments],
            cwd=directory,
            env=environment,
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise Refusal("REPOSITORY_UNAVAILABLE", f"git {arguments[0]}: timeout") from None
    if result.returncode != 0:
        lines = result.stderr.strip().splitlines() or ["unknown error"]
        raise Refusal("REPOSITORY_UNAVAILABLE", f"git {arguments[0]}: {lines[-1][:300]}")
    return result.stdout.strip()


def check_source_ref(repository: Repository, event: dict[str, Any]) -> None:
    if repository.ref is not None and repository.ref != event["release"]:
        raise Refusal("SOURCE_REF_MISMATCH")


def _clone(url: str, ref: str, directory: Path) -> None:
    if urlsplit(url).username or urlsplit(url).password:
        raise Refusal("INVALID_INPUT", "repository.url: credentials are not allowed")
    if url.startswith("-"):
        raise Refusal("INVALID_INPUT", "repository.url")
    if not re.match(r"^\w+://", url):
        url = str(Path(url).expanduser().resolve())
    _git(directory, "clone", "--quiet", "--no-checkout", "--no-tags", "--", url, ".")
    _git(directory, "checkout", "--quiet", "--detach", ref)


def _write_files(files: dict[str, str], directory: Path) -> None:
    for path, content in files.items():
        parts = safe_parts(path)
        if parts is None:
            raise Refusal("PATH_DENIED", path[:200])
        target = directory.joinpath(*parts)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content.encode("utf-8"))
        except OSError, UnicodeEncodeError:
            raise Refusal("INVALID_INPUT", f"repository.files: {path[:200]}") from None
    _git(directory, "init", "--quiet", "--initial-branch=main")
    _git(directory, "add", "--all", "--force")
    _git(directory, "commit", "--quiet", "--allow-empty", "--message", "base")


class Workspace:
    def __init__(self, root: Path, base_sha: str) -> None:
        self.root = root
        self.base_sha = base_sha

    def resolve(self, parts: tuple[str, ...]) -> Path | None:
        """Путь внутри копии. Символическая ссылка на любом уровне считается отказом."""
        current = self.root
        for part in PurePosixPath(*parts).parts:
            current = current / part
            if current.is_symlink():
                return None
        return current


@contextmanager
def open_workspace(
    repository: Repository, event: dict[str, Any], run_id: str | None = None
) -> Iterator[Workspace]:
    """Создаёт копию, сверяет ревизию с релизом события и удаляет копию после работы."""
    check_source_ref(repository, event)
    directory = var_dir() / "work" / (run_id or uuid4().hex)
    directory.mkdir(parents=True)
    try:
        if repository.files is not None:
            _write_files(repository.files, directory)
        elif repository.url:
            release = repository.ref or event["release"]
            if not re.fullmatch(r"[0-9a-f]{40}", release):
                raise Refusal("INVALID_INPUT", "repository.ref")
            _clone(repository.url, release, directory)
        else:
            raise Refusal("INVALID_INPUT", "repository: url or files is required")
        base_sha = _git(directory, "rev-parse", "HEAD")
        if repository.files is None and base_sha != event["release"]:
            raise Refusal("SOURCE_REF_MISMATCH")
        yield Workspace(directory, base_sha)
    finally:
        shutil.rmtree(directory, ignore_errors=True)
