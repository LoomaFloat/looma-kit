"""Движок изображений на процессоре: пейзаж по промпту без весов.

Показывает договор языка изображений (`kinds: [image]`):

- `POST /v1/images/generations` принимает запрос в формате OpenAI: `prompt`,
  `n`, `size`, по желанию `seed`. Отвечает `{"created", "data": [{"b64_json"}]}`
  всегда байтами в base64: ссылки клиенту площадка делает сама. Счёт идёт по
  числу элементов `data`;
- `/v1/images/edits` язык не требует: движок без него отвечает 404, и клиент
  видит отказ;
- свой API есть у любого движка: здесь `GET /palette?prompt=…` отдаёт цвета,
  которыми движок нарисует этот промпт. Клиент зовёт его по адресу
  `/v1/run/<модель>/palette?prompt=…`;
- порт в `LOOMA_SERVE_PORT`, готовность `GET /health`, имя модели в
  `LOOMA_MODEL_ID`, поля формы модели в `LOOMA_ENGINE_OPTIONS`.

Одно и то же описание с тем же `seed` даёт одно и то же изображение.

    LOOMA_SERVE_PORT=8000 python -m cpu_image.server
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import random
import struct
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

MODEL_ID = os.environ.get("LOOMA_MODEL_ID", "cpu-image")
OPTIONS = json.loads(os.environ.get("LOOMA_ENGINE_OPTIONS") or "{}")
SIZES = (256, 512, 768, 1024)
MAX_N = 4


def png(width: int, height: int, rows) -> bytes:
    """PNG из строк пикселей (RGB по байту на канал) без сторонних пакетов."""
    raw = b"".join(b"\x00" + bytes(row) for row in rows)

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))

    head = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", head)
            + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


def palette(prompt: str, seed: int = 0, time_of_day: str = "day") -> dict:
    """Цвета пейзажа: из отпечатка промпта и seed."""
    pick = random.Random(int(hashlib.sha256(f"{seed}/{prompt}".encode()).hexdigest(), 16))

    def color(low: int, high: int) -> list:
        return [pick.randint(low, high) for _ in range(3)]

    night = time_of_day == "night"
    return {"sky_top": color(0, 60) if night else color(60, 160),
            "sky_low": color(20, 90) if night else color(170, 255),
            "sun": [235, 235, 210] if night else color(220, 255),
            "hills": [color(10, 70) if night else color(30, 160) for _ in range(3)]}


def draw(prompt: str, width: int, height: int, seed: int = 0,
         time_of_day: str = "day") -> bytes:
    """Небо с переходом, солнце или луна и три гряды холмов."""
    colors = palette(prompt, seed, time_of_day)
    pick = random.Random(f"{seed}/{prompt}/shape")
    sun_x, sun_y = pick.uniform(0.2, 0.8) * width, pick.uniform(0.15, 0.4) * height
    sun_r = min(width, height) * pick.uniform(0.06, 0.11)
    ridges = [(pick.uniform(0.45, 0.8) * height, pick.uniform(0.02, 0.08) * height,
               pick.uniform(1.5, 5.0), pick.uniform(0, math.tau)) for _ in range(3)]
    ridges.sort(key=lambda r: r[0])
    # Верх каждой гряды по столбцам: от строки он не зависит.
    tops = [[base + amp * math.sin(freq * math.tau * x / width + phase) for x in range(width)]
            for base, amp, freq, phase in ridges]
    rows = []
    for y in range(height):
        t = y / max(1, height - 1)
        sky = [int(a + (b - a) * t) for a, b in zip(colors["sky_top"], colors["sky_low"])]
        row = bytearray()
        for x in range(width):
            pixel = sky
            if (x - sun_x) ** 2 + (y - sun_y) ** 2 <= sun_r ** 2:
                pixel = colors["sun"]
            for index in range(len(ridges)):
                if y >= tops[index][x]:
                    pixel = colors["hills"][index]
            row.extend(pixel)
        rows.append(row)
    return png(width, height, rows)


def size_of(value) -> tuple:
    """`size` OpenAI («512x512»); стороны из SIZES."""
    text = str(value or "512x512").lower()
    try:
        width, height = (int(part) for part in text.split("x", 1))
    except ValueError:
        raise ValueError(f"size: ширина x высота из {', '.join(map(str, SIZES))}") from None
    if width not in SIZES or height not in SIZES:
        raise ValueError(f"size: стороны из {', '.join(map(str, SIZES))}")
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

    def do_GET(self) -> None:                     # noqa: N802
        url = urlsplit(self.path)
        if url.path == "/health":
            self._json(200, {"status": "ok", "model": MODEL_ID})
        elif url.path == "/palette":
            query = parse_qs(url.query)
            prompt = (query.get("prompt") or [""])[0]
            seed = int((query.get("seed") or ["0"])[0] or 0)
            self._json(200, palette(prompt, seed, str(OPTIONS.get("time") or "day")))
        else:
            self._error(404, "нет такого адреса")

    def do_POST(self) -> None:                    # noqa: N802
        if urlsplit(self.path).path != "/v1/images/generations":
            self._error(404, "нет такого адреса: правок изображений этот движок не делает")
            return
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            prompt = str(body.get("prompt") or "").strip()
            width, height = size_of(body.get("size"))
            n = int(body.get("n") or 1)
            seed = int(body.get("seed") or 0)
        except (ValueError, TypeError, AttributeError) as exc:
            self._error(400, str(exc) if isinstance(exc, ValueError) and "size" in str(exc)
                        else "нужен JSON с полем prompt")
            return
        if not prompt:
            self._error(400, "нужно поле prompt")
            return
        if not 1 <= n <= MAX_N:
            self._error(400, f"n: от 1 до {MAX_N}")
            return
        time_of_day = str(OPTIONS.get("time") or "day")
        data = [{"b64_json": base64.b64encode(
                    draw(prompt, width, height, seed + index, time_of_day)).decode(),
                 "revised_prompt": prompt} for index in range(n)]
        self._json(200, {"created": int(time.time()), "data": data})


def main() -> None:
    port = int(os.environ["LOOMA_SERVE_PORT"])
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
