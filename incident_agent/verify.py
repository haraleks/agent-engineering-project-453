"""Независимая проверка поведения: живое приложение с чистой базой и настоящие запросы.

Запросы и ожидания заданы здесь. Модель видит результат, но изменить проверку не может.
"""

import json
import math
import shutil
import socket
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urljoin
from uuid import uuid4

import httpx2

from .application import COMMAND_TIMEOUT_SECONDS, Application
from .process import Running

HOST = "127.0.0.1"
START_TIMEOUT_SECONDS = 15.0
REQUEST_TIMEOUT_SECONDS = 5.0
MAX_BODY_BYTES = 1_000_000
MAX_EXCERPT = 300
MAX_SERVER_OUTPUT = 2_000
CONTROLS = ("control:catalog", "control:cart", "control:coupon")
TARGETS = {
    "/api/search": ("target:search:0", "target:search:1", "target:search:2"),
    "/api/cart": ("target:cart:0", "target:cart:1", "target:cart:2"),
    "/api/orders": ("target:order:1", "target:order:2", "target:order:3"),
}
SEARCH_TERMS = ("Книга", "бЛоКнОт", "not-a-product-739")
# Адрес строит код кандидата, поэтому он исполняется отдельным процессом без ключей.
SEARCH_URLS = (
    "const { searchUrl } = await import(process.argv[1]);"
    "console.log(JSON.stringify(process.argv.slice(2).map((term) => searchUrl(term))));"
)


class Probe:
    """Запросы одной проверки и их результаты."""

    def __init__(
        self, application: Application, client: httpx2.Client, base: str, deadline: float
    ) -> None:
        self.application = application
        self.base = base
        self.checks: list[dict[str, Any]] = []
        self.lines: list[str] = []
        self._client = client
        self._deadline = deadline

    def left(self, limit: float) -> float:
        """Остаток времени, не больше limit. Ноль означает, что пора остановиться."""
        stop = self.application.stop
        return 0.0 if stop and stop.is_set() else min(limit, self._deadline - time.monotonic())

    def fetch(self, method: str, url: str, body: Any = None) -> tuple[int | None, str]:
        """Статус и тело ответа. Без ответа статус равен None, а вместо тела стоит причина."""
        started = time.monotonic()
        limit = self.left(REQUEST_TIMEOUT_SECONDS)
        if limit <= 0:
            return None, "время проверки закончилось"
        options = {} if body is None else {"json": body}
        content = bytearray()
        try:
            with self._client.stream(method, url, timeout=limit, **options) as response:
                for chunk in response.iter_bytes():
                    content.extend(chunk)
                    if len(content) > MAX_BODY_BYTES or time.monotonic() - started > limit:
                        return None, "ответ слишком большой или медленный"
                return response.status_code, content.decode("utf-8", "replace")
        except (httpx2.HTTPError, httpx2.InvalidURL, ValueError) as error:
            return None, type(error).__name__

    def check(
        self,
        name: str,
        method: str,
        path: Any,
        expected: Callable[[Any], bool],
        body: Any = None,
    ) -> Any:
        """Отправляет запрос и записывает исход. Возвращает разобранное тело ответа."""
        value, passed = None, False
        url = urljoin(f"{self.base}/", path) if isinstance(path, str) else ""
        if url.startswith(f"{self.base}/"):
            status, text = self.fetch(method, url, body)
        else:
            # Кандидат не должен увести проверку на другой сервер.
            status, text = None, "адрес запроса не ведёт на проверяемое приложение"
        if status is not None and 200 <= status < 300:
            try:
                value = json.loads(text)
                passed = bool(expected(value))
            except ValueError, KeyError, TypeError, IndexError, AttributeError, RecursionError:
                passed = False
        self.checks.append({"name": name, "status": status, "passed": passed})
        sent = "" if body is None else f" {json.dumps(body)}"
        line = f"{'ok  ' if passed else 'FAIL'} {name}: {method} {str(path)[:MAX_EXCERPT]}{sent}"
        self.lines.append(line if passed else f"{line} -> {status}: {text[:MAX_EXCERPT]}")
        return value


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _is_catalog(value: Any) -> bool:
    return len(value["products"]) == 3 and all(
        isinstance(product["id"], int)
        and isinstance(product["name"], str)
        and _is_number(product["price"])
        for product in value["products"]
    )


def _single_line(price: Any) -> Callable[[Any], bool]:
    return lambda cart: _is_number(price) and cart["total"] == price and len(cart["lines"]) == 1


def _search_urls(probe: Probe) -> list[Any]:
    module = (probe.application.workspace.root / "public/api.js").as_uri()
    arguments = ["node", "--input-type=module", "-e", SEARCH_URLS, module, *SEARCH_TERMS]
    done = probe.application.run(arguments, max(0.0, probe.left(REQUEST_TIMEOUT_SECONDS)))
    try:
        urls = json.loads(done.output.strip().splitlines()[-1])
        if done.code == 0 and isinstance(urls, list) and len(urls) == len(SEARCH_TERMS):
            return urls
    except ValueError, IndexError:
        pass
    probe.lines.append(f"searchUrl не вернула адреса: {done.stopped or done.output[-MAX_EXCERPT:]}")
    return [None] * len(SEARCH_TERMS)


def _send_requests(probe: Probe, route: str) -> None:
    catalog = probe.check(CONTROLS[0], "GET", "/api/products", _is_catalog)
    # Ожидания считаются по каталогу. Без него ни один следующий запрос пройти не может.
    products = catalog["products"] if probe.checks[0]["passed"] else []
    first = products[0] if products else {"id": 1, "price": None}
    price = first["price"]
    item = {"productId": first["id"], "quantity": 1}

    probe.check(CONTROLS[1], "GET", "/api/cart", _single_line(price))
    probe.check(
        CONTROLS[2],
        "POST",
        "/api/orders",
        # Так округляет Math.round: половина идёт вверх.
        lambda order: bool(products) and order["total"] == math.floor(price * 0.9 + 0.5),
        {"items": [item], "coupon": "WELCOME"},
    )

    names = TARGETS[route]
    if route == "/api/search":
        for name, term, url in zip(names, SEARCH_TERMS, _search_urls(probe), strict=True):
            ids = [item["id"] for item in products if term.lower() in item["name"].lower()]
            probe.check(
                name,
                "GET",
                url,
                lambda found, ids=ids: (
                    bool(products) and [product["id"] for product in found["products"]] == ids
                ),
            )
    elif route == "/api/cart":
        for name in names:
            probe.check(
                name,
                "GET",
                "/api/cart?saved=1",
                lambda cart: (
                    _single_line(price)(cart) and cart["lines"][0]["productId"] == first["id"]
                ),
            )
    else:
        for quantity, name in enumerate(names, 1):
            probe.check(
                name,
                "POST",
                "/api/orders",
                lambda order, quantity=quantity: (
                    bool(products)
                    and order["total"] == price * quantity
                    and isinstance(order["id"], int)
                    and not isinstance(order["id"], bool)
                ),
                {"items": [{**item, "quantity": quantity}]},
            )


def _wait_ready(probe: Probe, server: Running, release: str, run_id: str) -> str | None:
    """Ждёт /health именно этой ревизии. Возвращает причину, если не дождался."""
    expires = time.monotonic() + START_TIMEOUT_SECONDS
    while True:
        if server.process.poll() is not None:
            return f"сервер завершился, код выхода {server.process.returncode}"
        status, text = probe.fetch("GET", f"{probe.base}/health")
        if status == 200:
            try:
                health = json.loads(text)
                if (health["release"], health["runId"]) == (release, run_id):
                    return None
            except ValueError, KeyError, TypeError, RecursionError:
                pass
            return f"/health отвечает не за ревизию {release}: {text[:MAX_EXCERPT]}"
        if time.monotonic() > expires or probe.left(1) <= 0:
            return f"сервер не ответил на /health: {text[:MAX_EXCERPT]}"
        time.sleep(0.05)


def _free_port() -> int:
    with socket.socket() as candidate:
        candidate.bind((HOST, 0))
        return candidate.getsockname()[1]


def verify(
    application: Application, route: str, release: str, timeout: float = COMMAND_TIMEOUT_SECONDS
) -> dict[str, Any]:
    """Запускает приложение из рабочей копии и возвращает Verification из контракта."""
    run_id = f"verify-{uuid4().hex[:12]}"
    port = _free_port()
    data = application.workspace.directory / f"data-{run_id}"
    environment = {
        "HOST": HOST,
        "PORT": str(port),
        "DATA_DIR": str(data),
        "RELEASE": release,
        "RUN_ID": run_id,
    }
    data.mkdir()
    try:
        # trust_env=False: прокси из окружения агента не должен видеть эти запросы.
        with (
            httpx2.Client(trust_env=False, headers={"x-run-id": run_id}) as client,
            application.serve(environment) as server,
        ):
            base = f"http://{HOST}:{port}"
            probe = Probe(application, client, base, time.monotonic() + timeout)
            failure = _wait_ready(probe, server, release, run_id)
            if failure:
                probe.lines.append(failure)
                names = (*CONTROLS, *TARGETS[route])
                probe.checks = [{"name": name, "status": None, "passed": False} for name in names]
            else:
                _send_requests(probe, route)
            if not all(check["passed"] for check in probe.checks):
                log = application.relative(server.output()).strip()
                probe.lines += ["Вывод сервера:", log[-MAX_SERVER_OUTPUT:]] if log else []
    finally:
        shutil.rmtree(data, ignore_errors=True)

    targets = [check["passed"] for check in probe.checks if check["name"].startswith("target:")]
    controls = [check["passed"] for check in probe.checks if check["name"].startswith("control:")]
    target_passed = len(targets) == 3 and all(targets)
    controls_passed = len(controls) == len(CONTROLS) and all(controls)
    return {
        "passed": target_passed and controls_passed,
        "targetPassed": target_passed,
        "controlsPassed": controls_passed,
        "release": release,
        "runId": run_id,
        "errors": targets.count(False),
        "successes": targets.count(True),
        "checks": probe.checks,
        "output": "\n".join(probe.lines),
    }
