"""Движок видео без весов: ролик по промпту из нарисованных кадров.

Показывает договор языка видео (`kinds: [video]`):

- `POST /v1/videos` получает JSON клиента: `prompt`, по желанию `seconds`,
  `size` («640x360»), `seed`. Вызов долгий: движок держит запрос открытым и
  отвечает самим файлом ролика (`video/mp4`). Задание, которое видит клиент
  (`/v1/videos`), площадка строит сама поверх этого вызова и хранит итог;
- счёт идёт по секундам: площадка читает длительность из заголовка mp4.
  Движок может назвать её сам заголовком `X-Looma-Units`;
- поля формы модели приходят в `LOOMA_ENGINE_OPTIONS` (здесь `fps`).

Кадры: небо с переходом, по которому идёт солнце, и волны внизу. Цвета берутся
из отпечатка промпта. Кодирует ffmpeg из пакета imageio-ffmpeg (H.264,
yuv420p): такой ролик играют браузеры и плееры.

    LOOMA_SERVE_PORT=8000 python -m frames_video.server
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import random
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

MODEL_ID = os.environ.get("LOOMA_MODEL_ID", "frames-video")
OPTIONS = json.loads(os.environ.get("LOOMA_ENGINE_OPTIONS") or "{}")
FPS = max(6, min(30, int(OPTIONS.get("fps") or 24)))
MAX_SECONDS = 10
MAX_SIDE = 1280
CAPABILITIES = {"video": {"tasks": ["frames"], "inputs": [], "limits": {"seconds": MAX_SECONDS}}}


def size_of(value) -> tuple:
    """`size` «ширинаxвысота»: чётные стороны от 64 до MAX_SIDE (yuv420p)."""
    text = str(value or "640x360").lower()
    try:
        width, height = (int(part) for part in text.split("x", 1))
    except ValueError:
        raise ValueError("size: ширина x высота, например 640x360") from None
    if not (64 <= width <= MAX_SIDE and 64 <= height <= MAX_SIDE) or width % 2 or height % 2:
        raise ValueError(f"size: чётные стороны от 64 до {MAX_SIDE}")
    return width, height


def frames(prompt: str, width: int, height: int, count: int, seed: int = 0):
    """Кадры RGB байтами: строка кадра собирается целиком, без цикла по точкам."""
    pick = random.Random(int(hashlib.sha256(f"{seed}/{prompt}".encode()).hexdigest(), 16))
    top = [pick.randint(20, 120) for _ in range(3)]
    low = [pick.randint(150, 255) for _ in range(3)]
    sun = bytes(pick.randint(220, 255) for _ in range(3))
    sea = [pick.randint(10, 90) for _ in range(3)]
    foam = bytes(min(255, c + 90) for c in sea)
    radius = min(width, height) * 0.08
    horizon = height * 0.65
    sky = [bytes(int(a + (b - a) * y / height) for a, b in zip(top, low)) for y in range(height)]
    water = [bytes(int(c * (1 - 0.4 * (y - horizon) / height)) for c in sea)
             for y in range(height)]
    for number in range(count):
        t = number / max(1, count - 1)
        sun_x, sun_y = width * (0.1 + 0.8 * t), horizon - height * 0.45 * math.sin(math.pi * t)
        wave = height * 0.02 * math.sin(math.tau * t * 2)
        rows = []
        for y in range(height):
            if y >= horizon + wave:
                band = int((y - horizon) / 6 + number / 3) % 7 == 0
                rows.append((foam if band else water[y]) * width)
                continue
            dy = y - sun_y
            if abs(dy) < radius:
                half = math.sqrt(radius * radius - dy * dy)
                left, right = max(0, int(sun_x - half)), min(width, int(sun_x + half))
                rows.append(sky[y] * left + sun * (right - left) + sky[y] * (width - right))
            else:
                rows.append(sky[y] * width)
        yield b"".join(rows)


def encode(path: Path, width: int, height: int, pictures) -> None:
    """Кадры в mp4 (H.264). Отдельной функцией: тест подменяет кодировщик."""
    import imageio_ffmpeg

    writer = imageio_ffmpeg.write_frames(
        str(path), (width, height), fps=FPS, codec="libx264", pix_fmt_in="rgb24",
        pix_fmt_out="yuv420p", macro_block_size=2,
        output_params=["-movflags", "+faststart"])
    writer.send(None)
    try:
        for picture in pictures:
            writer.send(picture)
    finally:
        writer.close()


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
        if urlsplit(self.path).path == "/health":
            self._json(200, {"status": "ok", "model": MODEL_ID, "capabilities": CAPABILITIES})
        else:
            self._error(404, "нет такого адреса")

    def do_POST(self) -> None:                    # noqa: N802
        if urlsplit(self.path).path != "/v1/videos":
            self._error(404, "нет такого адреса")
            return
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            prompt = str(body.get("prompt") or "").strip()
            seconds = float(body.get("seconds") or 4)
            width, height = size_of(body.get("size"))
            seed = int(body.get("seed") or 0)
        except (ValueError, TypeError, AttributeError) as exc:
            self._error(400, str(exc) if "size" in str(exc) else "нужен JSON с полем prompt")
            return
        if str(body.get("task") or "frames").strip().lower() != "frames" or body.get("conditions"):
            self._error(400, "Поддерживается только задача frames без входных медиа")
            return
        if not prompt:
            self._error(400, "нужно поле prompt")
            return
        if not 1 <= seconds <= MAX_SECONDS:
            self._error(400, f"seconds: от 1 до {MAX_SECONDS}")
            return
        count = max(2, round(seconds * FPS))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "video.mp4"
            try:
                encode(path, width, height, frames(prompt, width, height, count, seed))
            except Exception as exc:              # noqa: BLE001 — причина клиенту
                self._error(500, f"ролик не собрался: {exc}")
                return
            data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Content-Disposition", 'inline; filename="video.mp4"')
        # Секунды ролика: площадка прочтёт их и из mp4, здесь названы явно.
        self.send_header("X-Looma-Units", f"{count / FPS:.3f}")
        self.end_headers()
        self.wfile.write(data)


def main() -> None:
    port = int(os.environ["LOOMA_SERVE_PORT"])
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
