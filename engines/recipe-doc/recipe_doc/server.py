"""Движок, который принимает рецепт-документ: палитра JSON-ом и файл цветов.

Документ рецепта (`palette.json` рядом с манифестом):

    {"palette": ["#1d3557", "#457b9d", "#e63946"], "stripes": 7, "slant": 0.3}

- `palette`: от 2 до 16 цветов `#rrggbb`;
- `stripes`: сколько полос, от 1 до 64, по умолчанию 8;
- `slant`: наклон полос, от -1 до 1, по умолчанию 0;
- `extra`: по желанию имя приложенного файла, в котором ещё цвета, по одному
  в строке.

Договор рецепта-документа:

- блок `recipes` в looma-engine.yaml говорит площадке, что движок читает
  заголовки рецепта;
- к каждому вызову по имени рецепта площадка добавляет `X-Looma-Recipe`
  (`автор/рецепт@N`), `X-Looma-Recipe-Digest` (`sha256:<hex>` пакета),
  `X-Looma-Recipe-Url` (ссылка на пакет на час) и `X-Looma-Recipe-Files`
  (JSON `{имя: ссылка}`, если есть файлы). Пакет это JSON `{"document",
  "files", "weights"}`. Движок качает его один раз, сверяет SHA256 с отпечатком
  и держит разобранным по отпечатку: следующие вызовы того же рецепта не
  качают ничего;
- `POST /looma/recipe/check` (путь из `recipes.check`): площадка присылает
  `{recipe, digest, document, files, weights}` при сохранении версии и перед
  публикацией. 2xx: версия проверена, слова из `text` автор увидит рядом.
  4xx: отказ, слова из `error.message` автор увидит, версия не сохранится.

Вызов без рецепта (модель на этом движке напрямую) рисует палитрой по
умолчанию.

    LOOMA_SERVE_PORT=8000 python -m recipe_doc.server
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import struct
import threading
import time
import urllib.request
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

MODEL_ID = os.environ.get("LOOMA_MODEL_ID", "recipe-doc")
DEFAULT = {"palette": ["#264653", "#2a9d8f", "#e9c46a", "#f4a261", "#e76f51"],
           "stripes": 8, "slant": 0.0}
COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")
KEYS = {"palette", "stripes", "slant", "extra"}
SIZES = (256, 512, 768, 1024)
MAX_N = 4
FETCH_TIMEOUT_S = 30
#: Разобранные рецепты по отпечатку пакета.
RECIPES: dict = {}
_LOCK = threading.Lock()


class Bad(ValueError):
    """Документ не годится: слова для автора рецепта."""


def png(width: int, height: int, rows) -> bytes:
    raw = b"".join(b"\x00" + bytes(row) for row in rows)

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))

    head = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", head)
            + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


def colors_of(lines: str) -> list:
    out = []
    for number, line in enumerate(lines.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("//"):
            continue
        if not COLOR.match(line):
            raise Bad(f"файл цветов, строка {number}: {line[:20]!r} не цвет #rrggbb")
        out.append(line)
    return out


def parsed(document, extra: str = "") -> dict:
    """Документ, проверенный по договору движка. `extra` — текст файла цветов."""
    if not isinstance(document, dict):
        raise Bad("документ: JSON-объект с полем palette")
    unknown = sorted(set(document) - KEYS)
    if unknown:
        raise Bad(f"незнакомые поля: {', '.join(unknown)}; есть {', '.join(sorted(KEYS))}")
    palette = document.get("palette")
    if not isinstance(palette, list) or not palette:
        raise Bad("палитра пуста: в palette нужен список цветов #rrggbb")
    for color in palette:
        if not isinstance(color, str) or not COLOR.match(color):
            raise Bad(f"palette: {str(color)[:20]!r} не цвет #rrggbb")
    palette = palette + (colors_of(extra) if extra else [])
    if not 2 <= len(palette) <= 16:
        raise Bad(f"в палитре {len(palette)} цветов, нужно от 2 до 16")
    stripes = document.get("stripes", 8)
    if not isinstance(stripes, int) or isinstance(stripes, bool) or not 1 <= stripes <= 64:
        raise Bad("stripes: целое от 1 до 64")
    slant = document.get("slant", 0.0)
    if not isinstance(slant, (int, float)) or isinstance(slant, bool) or not -1 <= slant <= 1:
        raise Bad("slant: число от -1 до 1")
    return {"palette": palette, "stripes": stripes, "slant": float(slant)}


def fetch(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=FETCH_TIMEOUT_S) as answer:   # noqa: S310
        return answer.read()


def recipe_of(headers) -> dict:
    """Рецепт вызова по заголовкам площадки; без рецепта — палитра по умолчанию."""
    digest = str(headers.get("X-Looma-Recipe-Digest") or "")
    if not digest:
        return DEFAULT
    with _LOCK:
        known = RECIPES.get(digest)
    if known is not None:
        return known
    sha = digest.removeprefix("sha256:")
    package = fetch(headers["X-Looma-Recipe-Url"])
    if hashlib.sha256(package).hexdigest() != sha:
        raise Bad("пакет рецепта не сходится с отпечатком: ссылка устарела или подменена")
    doc = json.loads(package)
    document, files = doc.get("document"), doc.get("files") or {}
    extra = ""
    name = document.get("extra") if isinstance(document, dict) else None
    if name:
        links = json.loads(headers.get("X-Looma-Recipe-Files") or "{}")
        if name not in links or name not in files:
            raise Bad(f"extra: файла {name!r} в рецепте нет")
        data = fetch(links[name])
        if hashlib.sha256(data).hexdigest() != files[name]["sha256"]:
            raise Bad(f"файл {name!r} не сходится с отпечатком")
        extra = data.decode("utf-8")
    recipe = parsed(document, extra)
    with _LOCK:
        RECIPES[digest] = recipe
    return recipe


def rgb(color: str) -> list:
    return [int(color[i:i + 2], 16) for i in (1, 3, 5)]


def draw(prompt: str, recipe: dict, width: int, height: int, seed: int = 0) -> bytes:
    """Наклонные полосы цветами палитры; промпт и seed сдвигают узор."""
    colors = [rgb(c) for c in recipe["palette"]]
    shift = int(hashlib.sha256(f"{seed}/{prompt}".encode()).hexdigest()[:8], 16) % len(colors)
    stripes, slant = recipe["stripes"], recipe["slant"]
    band = max(1.0, (width + abs(slant) * height) / stripes)
    rows = []
    for y in range(height):
        row = bytearray()
        offset = slant * y
        for x in range(width):
            index = int((x + offset + abs(slant) * height) / band)
            row.extend(colors[(index + shift) % len(colors)])
        rows.append(row)
    return png(width, height, rows)


def size_of(value) -> tuple:
    text = str(value or "512x512").lower()
    try:
        width, height = (int(part) for part in text.split("x", 1))
    except ValueError:
        raise Bad(f"size: ширина x высота из {', '.join(map(str, SIZES))}") from None
    if width not in SIZES or height not in SIZES:
        raise Bad(f"size: стороны из {', '.join(map(str, SIZES))}")
    return width, height


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args) -> None:
        pass

    def _json(self, status: int, body: dict) -> None:
        raw = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _error(self, status: int, message: str) -> None:
        self._json(status, {"error": {"message": message}})

    def _body(self):
        return json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")

    def do_GET(self) -> None:                     # noqa: N802
        if urlsplit(self.path).path == "/health":
            self._json(200, {"status": "ok", "model": MODEL_ID})
        else:
            self._error(404, "нет такого адреса")

    def do_POST(self) -> None:                    # noqa: N802
        path = urlsplit(self.path).path
        if path == "/looma/recipe/check":
            self.check()
        elif path == "/v1/images/generations":
            self.generate()
        else:
            self._error(404, "нет такого адреса")

    def check(self) -> None:
        """Проверка документа при сохранении версии и перед публикацией."""
        try:
            body = self._body()
            document = body.get("document")
            files = body.get("files") or {}
            extra = ""
            name = document.get("extra") if isinstance(document, dict) else None
            if name:
                if name not in files:
                    raise Bad(f"extra: файла {name!r} в рецепте нет, приложите его")
                data = fetch(files[name]["url"])
                if hashlib.sha256(data).hexdigest() != files[name]["sha256"]:
                    raise Bad(f"файл {name!r} не сходится с отпечатком")
                extra = data.decode("utf-8")
            recipe = parsed(document, extra)
        except Bad as exc:
            self._error(422, str(exc))
            return
        except (ValueError, AttributeError, KeyError):
            self._error(400, "нужен JSON {recipe, digest, document, files}")
            return
        self._json(200, {"text": f"палитра из {len(recipe['palette'])} цветов, "
                                 f"полос {recipe['stripes']}"})

    def generate(self) -> None:
        try:
            body = self._body()
            prompt = str(body.get("prompt") or "").strip()
            width, height = size_of(body.get("size"))
            n = int(body.get("n") or 1)
            seed = int(body.get("seed") or 0)
            recipe = recipe_of(self.headers)
        except Bad as exc:
            self._error(422, str(exc))
            return
        except (ValueError, TypeError, AttributeError):
            self._error(400, "нужен JSON с полем prompt")
            return
        except OSError as exc:
            self._error(502, f"рецепт не скачался: {exc}")
            return
        if not prompt:
            self._error(400, "нужно поле prompt")
            return
        if not 1 <= n <= MAX_N:
            self._error(400, f"n: от 1 до {MAX_N}")
            return
        data = [{"b64_json": base64.b64encode(
                    draw(prompt, recipe, width, height, seed + index)).decode()}
                for index in range(n)]
        self._json(200, {"created": int(time.time()), "data": data})


def main() -> None:
    port = int(os.environ["LOOMA_SERVE_PORT"])
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
