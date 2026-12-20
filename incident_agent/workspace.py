"""Отдельная Git-копия приложения для одного запуска."""

import hashlib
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
WRITABLE_DIRECTORIES = ("src", "public", "tests")
TELEMETRY = "src/telemetry.ts"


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
            # Хук мог появиться в .git уже после создания копии.
            ["git", "-c", f"core.hooksPath={os.devnull}", *arguments],
            cwd=directory,
            env=environment,
            capture_output=True,
            text=True,
            errors="replace",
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
    """Копия приложения в `root`. В `directory` рядом лежат файлы, которых нет в репозитории.

    Исходное содержимое хранится в памяти агента: тест модели исполняется с правами
    пользователя и мог бы изменить не только файлы копии, но и её каталог .git.
    """

    def __init__(self, root: Path, base_sha: str) -> None:
        self.root = root
        self.directory = root.parent
        self.base_sha = base_sha
        self.base = self._contents(WRITABLE_DIRECTORIES)
        tests = {path.casefold() for path in self.base if path.startswith("tests/")}
        self._protected = {TELEMETRY, *tests}
        self._service = self._service_digests()

    def _contents(self, directories: tuple[str, ...]) -> dict[str, bytes]:
        found = {}
        for name in directories:
            if (self.root / name).is_symlink():
                continue
            for directory, _, files in os.walk(self.root / name):
                for file in files:
                    path = Path(directory, file)
                    if path.is_file() and not path.is_symlink():
                        found[path.relative_to(self.root).as_posix()] = path.read_bytes()
        return found

    def _service_digests(self) -> dict[str, str]:
        """Хеши всех файлов вне рабочих каталогов, включая CI и настройки Git."""
        digests = {}
        skipped = {*WRITABLE_DIRECTORIES, "node_modules", ".git/objects", ".git/logs"}
        for directory, names, files in os.walk(self.root):
            parent = Path(directory).relative_to(self.root)
            names[:] = [name for name in names if (parent / name).as_posix() not in skipped]
            for file in files:
                relative = (parent / file).as_posix()
                path = Path(directory, file)
                if relative == ".git/index":
                    continue
                content = os.readlink(path).encode() if path.is_symlink() else path.read_bytes()
                digests[relative] = hashlib.sha256(content).hexdigest()
        return digests

    def is_protected(self, path: str) -> bool:
        """Телеметрия и существующие тесты. На macOS Telemetry.ts и telemetry.ts один файл."""
        return path.casefold() in self._protected

    def changed_files(self) -> dict[str, str]:
        """Полное содержимое файлов src, public и tests, которые отличаются от базы."""
        current = self._contents(WRITABLE_DIRECTORIES)
        return {
            path: content.decode("utf-8", "replace")
            for path, content in sorted(current.items())
            if self.base.get(path) != content
        }

    def protected_changes(self) -> list[str]:
        """Изменённые или пропавшие файлы, которые обязаны остаться исходными."""
        current = self._contents(WRITABLE_DIRECTORIES)
        changed = {
            path
            for path, content in self.base.items()
            if path not in current or (self.is_protected(path) and current[path] != content)
        }
        service = self._service_digests()
        changed |= {path for path, value in self._service.items() if service.get(path) != value}
        return sorted(changed)

    def write(self, path: str, content: bytes) -> None:
        target = self.resolve(tuple(path.split("/")))
        if target is None:
            raise Refusal("PATH_DENIED", path[:200])
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)

    def commit(self, message: str) -> dict[str, Any]:
        """Локальный коммит кандидата поверх базы: SHA коммита и дерева, патч, файлы.

        HEAD и ветки не меняются. Индекс собирается заново от базы: запущенный тест
        мог добавить в него посторонние файлы.
        """
        changed = self.changed_files()
        _git(self.root, "read-tree", self.base_sha)
        _git(self.root, "add", "--force", "--", *(f":(literal){path}" for path in changed))
        tree = _git(self.root, "write-tree")
        commit = _git(self.root, "commit-tree", tree, "-p", self.base_sha, "-m", message)
        options = ("--no-color", "--no-ext-diff", "--no-textconv")
        patch = _git(self.root, "diff", *options, self.base_sha, commit)
        # Файлы в виде, который принимает Git Database API. Если содержимое не передаётся
        # текстом точно, SHA опубликованного дерева не совпадёт, и публикация остановится.
        files = [
            {
                "path": path,
                "mode": _git(self.root, "ls-tree", commit, "--", path).split()[0],
                "type": "blob",
                "content": content,
            }
            for path, content in changed.items()
        ]
        return {"commit": commit, "tree": tree, "patch": f"{patch}\n", "files": files}

    def _replace_sources(self, contents: dict[str, bytes]) -> None:
        current = self._contents(("src", "public"))
        for path in current.keys() - contents.keys():
            (self.root / path).unlink()
        for path, content in contents.items():
            if current.get(path) != content:
                self.write(path, content)

    @contextmanager
    def base_sources(self) -> Iterator[None]:
        """Временно возвращает src и public к базе. Новые тесты остаются на месте."""
        candidate = self._contents(("src", "public"))
        original = {path: text for path, text in self.base.items() if not path.startswith("tests/")}
        self._replace_sources(original)
        try:
            yield
        finally:
            self._replace_sources(candidate)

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
    container = var_dir() / "work" / (run_id or uuid4().hex)
    directory = container / "app"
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
        # В режиме files .gitignore может не быть, а линтер и Git не должны видеть пакеты.
        exclude = directory / ".git/info/exclude"
        exclude.parent.mkdir(exist_ok=True)
        exclude.write_text("/node_modules/\n", encoding="utf-8")
        yield Workspace(directory, base_sha)
    finally:
        shutil.rmtree(container, ignore_errors=True)
