"""Эхо по кругу: движок из нескольких рангов на канале агента.

Показывает договор рангов с площадкой в одном файле:

- каждый ранг запускается той же командой; номер ранга приходит в
  `LOOMA_RANK`, число рангов в `LOOMA_GROUP_SIZE`;
- каждый ранг слушает свой `LOOMA_SERVE_PORT` на 127.0.0.1 и отвечает на
  `GET /health`. Вызовы площадка шлёт только рангу 0;
- сообщение соседу уходит запросом `POST $LOOMA_AGENT_URL/send` с заголовками
  `X-Looma-Task: $LOOMA_TASK_ID` и `X-Looma-To-Rank: <номер>`. Агент отвечает
  202 и сам везёт сообщение до узла соседа, напрямую или через реле;
- сообщение от соседа приходит на свой порт запросом `POST /looma/message` с
  заголовком `X-Looma-From-Rank`. Отвечать на него нужно сразу, а работу
  делать в отдельном потоке: агент ждёт ответа, прежде чем везти следующее.

Готовность: площадка ждёт, когда запущены все ранги и ранг 0 ответил на
`/health` кодом 200 и `{"status": "ok"}`. Запущен не значит слушает, поэтому
остальные ранги, начав слушать, сообщают о себе рангу 0 (`hello`), пока он не
ответит (`welcome`), а ранг 0 до этого отвечает на `/health` кодом 503.

Ранг 0 принимает чат в формате OpenAI, отправляет текст рангу 1, каждый ранг
дописывает свой номер и передаёт текст дальше, последний возвращает его
рангу 0, и тот отвечает. Запустить ранги у себя, с каналом вместо агента:

    looma engine run engines/ring --ranks 2 --port 8000
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MODEL_ID = os.environ.get("LOOMA_MODEL_ID", "ring")
RANK = int(os.environ.get("LOOMA_RANK") or 0)
SIZE = int(os.environ.get("LOOMA_GROUP_SIZE") or 1)
CHANNEL = os.environ.get("LOOMA_AGENT_URL", "").rstrip("/")
TASK = os.environ.get("LOOMA_TASK_ID", "")
#: Сколько ранг 0 ждёт, пока текст обойдёт круг.
ROUND_S = 30.0

#: Как часто ранг сообщает о себе рангу 0, пока тот не ответит.
HELLO_S = 2.0

#: Вызовы, которые ждут возвращения текста: номер → событие и ответ.
WAITING: dict = {}
#: Ранги, которые сообщили рангу 0 о себе.
PEERS: set = set()
#: Ранг 0 ответил этому рангу: сообщать о себе больше не нужно.
WELCOMED = threading.Event()


def send(rank: int, message: dict) -> None:
    """Сообщение рангу `rank` через канал агента."""
    request = urllib.request.Request(
        f"{CHANNEL}/send", data=json.dumps(message, ensure_ascii=False).encode(), method="POST",
        headers={"Content-Type": "application/json", "X-Looma-Task": TASK,
                 "X-Looma-To-Rank": str(rank)})
    with urllib.request.urlopen(request, timeout=10) as answer:
        if answer.status != 202:
            raise RuntimeError(f"канал агента ответил {answer.status}")


def received(message: dict) -> None:
    """Сообщение соседа: знакомство с рангом 0 или текст по кругу (дописать
    свой номер и передать дальше)."""
    if "hello" in message:
        PEERS.add(int(message["hello"]))
        send(int(message["hello"]), {"welcome": True})
        return
    if message.get("welcome"):
        WELCOMED.set()
        return
    trail = list(message.get("trail") or []) + [RANK]
    if RANK == 0:
        waiting = WAITING.get(message.get("id"))
        if waiting is not None:
            waiting["trail"] = trail
            waiting["done"].set()
        return
    send((RANK + 1) % SIZE, {**message, "trail": trail})


def round_trip(text: str) -> str:
    """Отправить текст по кругу и дождаться его у ранга 0."""
    if SIZE < 2 or not CHANNEL:
        return f"{text} (круг: 0)"
    asked = {"id": uuid.uuid4().hex, "done": threading.Event()}
    WAITING[asked["id"]] = asked
    try:
        send(1, {"id": asked["id"], "text": text, "trail": [0]})
        if not asked["done"].wait(ROUND_S):
            raise TimeoutError(f"текст не вернулся за {ROUND_S:g} с: ранг не отвечает")
    finally:
        WAITING.pop(asked["id"], None)
    return f"{text} (круг: {' → '.join(str(r) for r in asked['trail'])})"


def ready() -> bool:
    return RANK != 0 or SIZE < 2 or PEERS >= set(range(1, SIZE))


def hello() -> None:
    """Сообщать рангу 0 о себе, пока он не ответит: сообщение до ранга,
    который ещё не слушает, теряется."""
    while not WELCOMED.is_set():
        try:
            send(0, {"hello": RANK})
        except (OSError, RuntimeError) as exc:
            print(f"ring: ранг 0 пока не принял: {exc}", flush=True)
        WELCOMED.wait(HELLO_S)


def tokens(text: str) -> int:
    """Счёт для `usage`: у учебного движка это слова."""
    return len(text.split())


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args) -> None:        # запросы в лог задачи не пишем
        pass

    def _json(self, status: int, body: dict) -> None:
        raw = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _body(self) -> bytes:
        return self.rfile.read(int(self.headers.get("Content-Length") or 0))

    def do_GET(self) -> None:                     # noqa: N802
        if self.path == "/health":
            if ready():
                self._json(200, {"status": "ok", "model": MODEL_ID, "rank": RANK, "ranks": SIZE})
            else:
                waiting = sorted(set(range(1, SIZE)) - PEERS)
                self._json(503, {"status": "loading",
                                 "waiting": f"жду ранги {', '.join(map(str, waiting))}"})
        else:
            self._json(404, {"error": {"message": "нет такого адреса"}})

    def do_POST(self) -> None:                    # noqa: N802
        if self.path == "/looma/message":
            try:
                message = json.loads(self._body())
            except ValueError:
                self._json(400, {"error": {"message": "сообщение не JSON"}})
                return
            # Ответ сразу, работа в своём потоке: агент ждёт этого ответа.
            self._json(202, {})
            threading.Thread(target=received, args=(message,), daemon=True).start()
            return
        if self.path != "/v1/chat/completions" or RANK != 0:
            self._json(404, {"error": {"message": "нет такого адреса"}})
            return
        try:
            body = json.loads(self._body())
            said = next((m.get("content") for m in reversed(body["messages"])
                         if m.get("role") == "user" and isinstance(m.get("content"), str)), "")
        except (ValueError, KeyError, TypeError):
            self._json(400, {"error": {"message": "нужен JSON с полем messages"}})
            return
        try:
            text = round_trip(said)
        except (OSError, RuntimeError, TimeoutError) as exc:
            self._json(504, {"error": {"message": f"круг не замкнулся: {exc}"}})
            return
        usage = {"prompt_tokens": tokens(said), "completion_tokens": tokens(text),
                 "total_tokens": tokens(said) + tokens(text)}
        head = {"id": f"chatcmpl-{uuid.uuid4().hex}", "created": int(time.time()),
                "model": MODEL_ID}
        if not body.get("stream"):
            self._json(200, {**head, "object": "chat.completion", "usage": usage,
                             "choices": [{"index": 0, "finish_reason": "stop",
                                          "message": {"role": "assistant", "content": text}}]})
            return
        # Поток: текст одним событием, `usage` в последнем перед [DONE].
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        chunk = {**head, "object": "chat.completion.chunk"}
        for event in ({**chunk, "choices": [{"index": 0, "delta": {"content": text},
                                             "finish_reason": None}]},
                      {**chunk, "usage": usage,
                       "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}):
            self._chunk(f"data: {json.dumps(event, ensure_ascii=False)}\n\n")
        self._chunk("data: [DONE]\n\n")
        self._chunk("")

    def _chunk(self, data: str) -> None:
        raw = data.encode()
        self.wfile.write(f"{len(raw):X}\r\n".encode() + raw + b"\r\n")
        self.wfile.flush()


def main() -> None:
    port = int(os.environ.get("LOOMA_SERVE_PORT") or 8000)
    print(f"ring: ранг {RANK} из {SIZE} на порту {port}", flush=True)
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    if RANK != 0 and CHANNEL:
        threading.Thread(target=hello, name="hello", daemon=True).start()
    server.serve_forever()


if __name__ == "__main__":
    main()
