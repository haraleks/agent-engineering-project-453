"""Независимая проверка поведения на живом сервере маленького магазина."""

import threading
import time

import pytest

from incident_agent import verify as verify_module
from incident_agent.application import Application
from incident_agent.contracts import Repository
from incident_agent.verify import CONTROLS, TARGETS, verify
from incident_agent.workspace import open_workspace

from .shop import APPLICATION, FIXED_CLIENT, FIXES, OVERFITTED, SERVER, SHOP, needs_node

pytestmark = needs_node
NOTHING = {"errors": 3, "successes": 0, "passed": False}


@pytest.fixture
def check(event):
    """Проверяет магазин с подменёнными файлами. Сторонних пакетов ему для запуска не нужно."""

    def run(changes, route="/api/search", **options):
        files = {**APPLICATION, **changes}
        with open_workspace(Repository(files=files), event) as workspace:
            stop = options.pop("stop", None)
            application = Application(workspace, stop)
            result = verify(application, route, options.pop("release", "sha"), **options)
            assert not list(workspace.directory.glob("data-*"))
            assert workspace.changed_files() == {}
            return result

    return run


def outcome(result):
    return {name: result[name] for name in NOTHING}


@pytest.mark.parametrize("route", TARGETS)
def test_defect_and_fix_are_distinguished(check, route):
    broken = check({}, route)
    assert outcome(broken) == NOTHING
    assert (broken["targetPassed"], broken["controlsPassed"]) == (False, True)
    assert [item["name"] for item in broken["checks"]] == [*CONTROLS, *TARGETS[route]]
    assert [item["status"] for item in broken["checks"]] == [200, 200, 201, 500, 500, 500]
    assert "FAIL target:" in broken["output"]

    fixed = check(FIXES[route], route, release="candidate-sha")
    assert outcome(fixed) == {"errors": 0, "successes": 3, "passed": True}
    assert fixed["release"] == "candidate-sha"
    assert fixed["runId"] != broken["runId"]


@pytest.mark.parametrize(
    ("route", "changes", "failed"),
    [
        # Исправление под один пример.
        ("/api/search", {"src/search.ts": OVERFITTED}, ["target:search:1", "target:search:2"]),
        # Статус 200 без правильного содержимого.
        (
            "/api/cart",
            {"src/shop.ts": SHOP.replace("product.price", "(product?.price ?? 0)")},
            ["target:cart:0", "target:cart:1", "target:cart:2"],
        ),
        # Заказ без промокода получает скидку.
        (
            "/api/orders",
            {"src/shop.ts": SHOP.replace("input.coupon!", '(input.coupon ?? "WELCOME")')},
            ["target:order:1", "target:order:2", "target:order:3"],
        ),
        # Дефект исправлен ценой скидки.
        (
            "/api/orders",
            {"src/shop.ts": SHOP.replace("input.coupon!.trim()", '""')},
            ["control:coupon"],
        ),
    ],
)
def test_plausible_but_wrong_fixes_fail(check, route, changes, failed):
    result = check(changes, route)
    assert result["passed"] is False
    assert [item["name"] for item in result["checks"] if not item["passed"]] == failed


@pytest.mark.parametrize(
    "client",
    [
        "export const searchUrl = () => 'http://127.0.0.1:1/api/search?q=1';\n",
        "export const searchUrl = () => '//example.com/';\n",
        "export const searchUrl = () => 'http://127.0.0.1:1@example.com/';\n",
        "export const searchUrl = () => undefined;\n",
        "export const searchUrl = () => { throw new Error('no url'); };\n",
        "export const other = 1;\n",
        "process.exit(0);\n",
        "console.log('[1]'); process.exit(0);\n",
    ],
)
def test_client_cannot_redirect_or_break_verification(check, client):
    result = check({"public/api.js": client})
    assert outcome(result) == NOTHING
    assert result["controlsPassed"] is True
    assert [item["status"] for item in result["checks"][3:]] == [None] * 3


@pytest.mark.parametrize(
    ("server", "reason"),
    [
        ("console.log(JSON.stringify(process.env)); process.exit(3);\n", "код выхода 3"),
        ("setInterval(() => {}, 1000);\n", "не ответил"),
        (SERVER.replace("release: RELEASE", 'release: "other"'), "не за ревизию"),
        (SERVER.replace('if (url.pathname === "/health")', "if (true)"), "FAIL control:catalog"),
        (SERVER.replace("reply(200, { products });", "response.writeHead(200);"), "Timeout"),
        (
            SERVER.replace("{ products });", '{ products, more: "x".repeat(2e6) });'),
            "слишком большой",
        ),
    ],
)
def test_broken_server_fails_every_target(check, monkeypatch, server, reason):
    monkeypatch.setattr(verify_module, "START_TIMEOUT_SECONDS", 1.0)
    monkeypatch.setattr(verify_module, "REQUEST_TIMEOUT_SECONDS", 1.0)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "bait-value")
    started = time.monotonic()
    result = check({"src/server.ts": server, "public/api.js": FIXED_CLIENT})
    assert outcome(result) == NOTHING
    assert result["controlsPassed"] is False
    assert len(result["checks"]) == 6
    assert reason in result["output"]
    assert "bait-" not in result["output"]
    assert time.monotonic() - started < 15


def test_verification_obeys_time_limit_and_stop(check):
    silent = {"src/server.ts": "setInterval(() => {}, 1000);\n"}
    started = time.monotonic()
    assert outcome(check(silent, timeout=0.5)) == NOTHING
    stop = threading.Event()
    threading.Timer(0.5, stop.set).start()
    assert outcome(check(silent, stop=stop)) == NOTHING
    assert time.monotonic() - started < 8
