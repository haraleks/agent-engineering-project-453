"""Подставной GitHub: issue и PR в памяти, ветки и коммиты в настоящем Git-репозитории."""

import json
import os
import re
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

REPOSITORY = "student/incident-lab"


class Rejected(Exception):
    def __init__(self, status):
        self.status = status


class FakeGitHub:
    """`lose_response` и `faults` выполняют запись, но отвечают 502."""

    def __init__(self, directory):
        self.issues = []
        self.requests = []
        self.lose_response = False
        # Ключи вида "POST /pulls", значения: сколько ответов потерять.
        self.faults = {}
        # То же, но запрос не выполняется.
        self.outages = {}
        self.statuses = {}
        self.check_runs = [
            {"name": "check", "status": "completed", "conclusion": "success"},
            {"name": "lint", "status": "completed", "conclusion": "success"},
        ]
        self.directory = directory
        self.base = None
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _answer(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length)) if length else None
                address = urlsplit(self.path)
                path = address.path.removeprefix(f"/repos/{REPOSITORY}")
                request = {"method": self.command, "headers": dict(self.headers), "body": body}
                fake.requests.append({**request, "path": path})
                query = {name: values[0] for name, values in parse_qs(address.query).items()}
                status, value = fake.answer(self.command, path, query, body)
                payload = json.dumps(value).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_GET = do_POST = do_PATCH = _answer

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def git(self, *arguments, text=None, **environment):
        identity = {
            "GIT_AUTHOR_NAME": "GitHub",
            "GIT_AUTHOR_EMAIL": "noreply@github.com",
            "GIT_COMMITTER_NAME": "GitHub",
            "GIT_COMMITTER_EMAIL": "noreply@github.com",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_DIR": str(self.directory),
        }
        result = subprocess.run(
            ["git", *arguments],
            input=text,
            capture_output=True,
            text=True,
            env={**os.environ, **identity, **environment},
        )
        if result.returncode:
            raise Rejected(422)
        return result.stdout.strip()

    def load(self, files):
        """Заводит main с этими файлами, как репозиторий приложения на GitHub."""
        self.git("init", "--quiet", "--bare", str(self.directory))
        entries = [{"path": path, "content": content} for path, content in files.items()]
        tree = self._tree({"tree": entries})["sha"]
        self.base = self.git("commit-tree", tree, "-m", "Initial commit")
        self.git("update-ref", "refs/heads/main", self.base)

    def _tree(self, body):
        environment = {"GIT_INDEX_FILE": str(self.directory / "fake-index")}
        self.git("read-tree", body.get("base_tree") or "--empty", **environment)
        for entry in body["tree"]:
            blob = self.git("hash-object", "-w", "--stdin", text=entry["content"])
            value = f"{entry.get('mode', '100644')},{blob},{entry['path']}"
            self.git("update-index", "--add", "--cacheinfo", value, **environment)
        return {"sha": self.git("write-tree", **environment)}

    def tip(self, branch):
        try:
            return self.git("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}")
        except Rejected:
            return None

    def _commit(self, sha):
        # Как и подставной GitHub курса, неизвестный коммит читается как исходный.
        try:
            return self.git("rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}")
        except Rejected:
            return self.base

    def add(self, title="", body="", **extra):
        number = len(self.issues) + 1
        url = f"https://github.com/{REPOSITORY}/issues/{number}"
        issue = {"number": number, "html_url": url, "title": title, "body": body, "state": "open"}
        self.issues.append({**issue, **extra})
        return self.issues[-1]

    @property
    def pulls(self):
        return [issue for issue in self.issues if "pull_request" in issue]

    def answer(self, method, path, query, body):
        operation = f"{method} {path}"
        if operation in self.statuses:
            return self.statuses[operation], {}
        if self.outages.get(operation):
            self.outages[operation] -= 1
            return 503, {}
        try:
            status, value = self._route(method, path, query, body)
        except Rejected as rejected:
            return rejected.status, {}
        if self.faults.get(operation) or (self.lose_response and operation == "POST /issues"):
            self.lose_response = False
            self.faults[operation] = self.faults.get(operation, 1) - 1
            return 502, {}
        return status, value

    def _route(self, method, path, query, body):
        if path in {"/issues", "/pulls"} and method == "GET":
            size, page = int(query["per_page"]), int(query.get("page", 1))
            items = self.issues
            if path == "/pulls":
                owner, branch = query["head"].split(":")
                assert (owner, query["state"]) == ("student", "all")
                items = [item for item in self.pulls if item["head"]["ref"] == branch]
            return 200, items[(page - 1) * size : page * size]
        if path == "/issues":
            return 201, self.add(**body)
        if path == "/pulls":
            return 201, self._open_pull(body)
        if match := re.fullmatch(r"/pulls/(\d+)", path):
            pull = self.issues[int(match[1]) - 1]
            pull.update(body)
            return 200, pull
        if path == "/git/blobs":
            return 201, {"sha": "0" * 40}
        if path == "/git/trees":
            return 201, self._tree(body)
        if path == "/git/commits":
            parents = [part for sha in body["parents"] for part in ("-p", self._commit(sha))]
            sha = self.git("commit-tree", body["tree"], *parents, "-m", body["message"])
            return 201, {"sha": sha}
        if match := re.fullmatch(r"/git/commits/([0-9a-f]+)", path):
            sha = self._commit(match[1])
            tree, message = (
                self.git("log", "-1", f"--format={part}", sha) for part in ("%T", "%B")
            )
            return 200, {"sha": sha, "tree": {"sha": tree}, "message": message}
        if match := re.fullmatch(r"/git/refs?/heads/(.+)", path):
            return 200, self._reference(method, match[1], body)
        if path == "/git/refs":
            branch = body["ref"].removeprefix("refs/heads/")
            if self.tip(branch):
                raise Rejected(422)
            self.git("update-ref", body["ref"], self._commit(body["sha"]))
            return 201, {}
        if re.fullmatch(r"/commits/[0-9a-f]{40}/check-runs", path):
            runs = [{"html_url": f"https://ci/{run['name']}", **run} for run in self.check_runs]
            return 200, {"total_count": len(runs), "check_runs": runs}
        raise Rejected(404)

    def _reference(self, method, branch, body):
        tip = self.tip(branch)
        if tip is None:
            raise Rejected(404)
        if method == "PATCH":
            assert body["force"] is False
            self.git("merge-base", "--is-ancestor", tip, body["sha"])
            self.git("update-ref", f"refs/heads/{branch}", body["sha"])
        return {"object": {"sha": self.tip(branch)}}

    def _open_pull(self, body):
        head, base = body.pop("head"), body.pop("base")
        opened = [pull for pull in self.pulls if pull["state"] == "open"]
        if not self.tip(head) or head == base or head in [pull["head"]["ref"] for pull in opened]:
            raise Rejected(422)
        pull = self.add(**body, pull_request={}, head={"ref": head}, base={"ref": base})
        pull["html_url"] = pull["html_url"].replace("/issues/", "/pull/")
        return pull

    def writes(self):
        return [request for request in self.requests if request["method"] != "GET"]

    def target(self, **extra):
        return {"repository": REPOSITORY, "apiBase": self.url, **extra}

    def close(self):
        self.server.shutdown()
        self.server.server_close()
