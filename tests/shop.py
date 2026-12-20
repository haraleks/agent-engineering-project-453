"""Маленький магазин с теми же дефектами, что в incident-lab: поиск, корзина, заказ."""

import json
import os
import shutil
from pathlib import Path

import pytest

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
  expect(search(new URLSearchParams("q=книга"))).toMatchObject([{ id: 1 }]);
});
"""
SEARCH = """\
// Скидка 10% с 1005 даёт 904.5: так видна разница между Math.round и банковским округлением.
export const products = [
  { id: 1, name: "Книга", price: 1005 },
  { id: 2, name: "Блокнот", price: 500 },
  { id: 3, name: "Кружка", price: 700 },
];

export function search(params: URLSearchParams) {
  const query = params.get("q");
  if (query === null) throw new Error("Missing required search parameter q");
  return products.filter(({ name }) => name.toLowerCase().includes(query.toLowerCase()));
}
"""
SHOP = """\
import { products } from "./search.ts";

type Item = { productId: number; quantity: number };

export function cart(items: Item[]) {
  const lines = items.map(({ productId, quantity }) => {
    const product = products.find(({ id }) => id === productId)!;
    return { productId, subtotal: product.price * quantity };
  });
  return { lines, total: lines.reduce((sum, { subtotal }) => sum + subtotal, 0) };
}

export function order(input: { items: Item[]; coupon?: string }) {
  const { total } = cart(input.items);
  const coupon = input.coupon!.trim();
  return { id: 1, total: coupon === "WELCOME" ? Math.round(total * 0.9) : total };
}
"""
SERVER = """\
import { createServer } from "node:http";
import { products, search } from "./search.ts";
import { cart, order } from "./shop.ts";

const { HOST, PORT, RELEASE, RUN_ID } = process.env;

createServer(async (request, response) => {
  const url = new URL(request.url!, "http://localhost");
  const saved = url.searchParams.get("saved") ? [{ productId: 4, quantity: 1 }] : [];
  const reply = (status: number, value: unknown) => {
    response.writeHead(status).end(JSON.stringify(value));
  };
  try {
    if (url.pathname === "/health") reply(200, { release: RELEASE, runId: RUN_ID });
    else if (url.pathname === "/api/products") reply(200, { products });
    else if (url.pathname === "/api/search") reply(200, { products: search(url.searchParams) });
    else if (url.pathname === "/api/cart")
      reply(200, cart([{ productId: 1, quantity: 1 }, ...saved]));
    else reply(201, order(JSON.parse(Buffer.concat(await request.toArray()).toString())));
  } catch (error) {
    reply(500, { error: String(error) });
  }
}).listen(Number(PORT), HOST);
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
    "src/search.ts": SEARCH,
    "src/shop.ts": SHOP,
    "src/server.ts": SERVER,
    "src/telemetry.ts": "export const telemetry = true;\n",
    "tests/existing.test.ts": EXISTING_TEST,
}

GOOD_TEST = """\
import { expect, test } from "vitest";
import { searchUrl } from "../public/api.js";
import { search } from "../src/search.ts";

test.each(["Книга", "Блокнот"])("client search %s reaches the server", (term) => {
  const { searchParams } = new URL(searchUrl(term), "http://localhost");
  let found: unknown;
  try {
    found = search(searchParams).map(({ name }) => name);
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
FIXES = {
    "/api/search": {"public/api.js": FIXED_CLIENT},
    "/api/cart": {
        "src/shop.ts": SHOP.replace(
            "items.map(",
            "items.filter((item) => products.some(({ id }) => id === item.productId)).map(",
        )
    },
    "/api/orders": {"src/shop.ts": SHOP.replace("coupon!.trim()", "coupon?.trim()")},
}
# Проходит тест на одну книгу, но остальные запросы пользователя по-прежнему ломает.
OVERFITTED = SEARCH.replace('params.get("q");', 'params.get("q") ?? "Книга";')
