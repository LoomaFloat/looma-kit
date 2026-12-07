"""Конвейер слоёв: языковая модель на нескольких рангах.

Слои модели делятся между рангами по порядку: из 24 слоёв на двух рангах ранг 0
держит слои 0–11, ранг 1 слои 12–23. У каждого ранга на карте только его доля
весов, поэтому модель больше одной карты встаёт на нескольких.

Как идёт ответ:

- ранг 0 принимает чат, переводит текст в токены и считает свои слои;
- промежуточные состояния (тензор) он шлёт рангу 1 по каналу агента;
  каждый следующий ранг считает свои слои и шлёт дальше;
- последний ранг считает итоговую нормировку и выход модели, выбирает
  следующий токен и возвращает его рангу 0;
- ранг 0 дописывает токен и начинает следующий шаг, пока не наберёт
  ответ или модель не закончит.

Договор рангов тот же, что у образца `ring`: номер ранга в `LOOMA_RANK`, число
рангов в `LOOMA_GROUP_SIZE`, отправка соседу `POST $LOOMA_AGENT_URL/send` с
`X-Looma-Task` и `X-Looma-To-Rank`, приём на своём порту `POST /looma/message`
с `X-Looma-From-Rank`. Ранг 0 отвечает здоровьем 200, когда загрузил свою долю
и все остальные ранги сообщили, что загрузили свои.

Чего образец не делает, ради простоты:

- кэша внимания нет: каждый шаг заново считает весь текст. Для образца это
  быстро, у настоящего конвейера кэш держит каждый ранг для своих слоёв;
- каждый ранг сначала читает веса целиком в память машины и оставляет свою
  долю. На карту идёт только доля, а настоящий движок читает из файлов весов
  только свои слои;
- модели берутся устройства Llama и Qwen: `model.layers`, `model.norm`,
  `model.embed_tokens`, `lm_head`.

Запустить у себя два ранга на одной машине, с каналом вместо агента:

    pip install -r requirements.txt
    looma engine run engines/layers --ranks 2 --weights Qwen/Qwen2.5-0.5B-Instruct
"""

from __future__ import annotations

import io
import json
import os
import queue
import threading
import time
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional, Tuple

# Загрузчик xet на части машин обрывает большие закачки; обычный HTTP надёжнее.
os.environ.setdefault("HF_HUB_DISABLE_XET", "1")

MODEL_ID = os.environ.get("LOOMA_MODEL_ID", "layers")
REPO = os.environ.get("LOOMA_MODEL", "")
#: Коммит весов, закреплённый записью весов модели: все ранги берут его.
REVISION = os.environ.get("LOOMA_MODEL_REVISION", "").strip() or None
OPTIONS = json.loads(os.environ.get("LOOMA_ENGINE_OPTIONS") or "{}")
RANK = int(os.environ.get("LOOMA_RANK") or 0)
SIZE = int(os.environ.get("LOOMA_GROUP_SIZE") or 1)
CHANNEL = os.environ.get("LOOMA_AGENT_URL", "").rstrip("/")
TASK = os.environ.get("LOOMA_TASK_ID", "")
LAST = SIZE - 1
#: Предел длины ответа: запрос может просить меньше, но не больше.
MAX_TOKENS = max(1, min(2048, int(OPTIONS.get("max_tokens") or 256)))
#: Сколько ранг 0 ждёт следующий токен от последнего ранга.
STEP_S = 120.0
#: Как часто ранги сообщают рангу 0, что готовы: он мог подняться позже них.
READY_EVERY_S = 5.0
DOWNLOAD_ATTEMPTS = 3

STATE = {"ready": False, "stage": "запуск", "device": "", "layers": ""}
ENGINE: dict = {}
#: Ранги, которые сообщили рангу 0, что загрузили свою долю.
PEERS: set = set()
#: Шаги, которые ждут токен от последнего ранга: (вызов, шаг) → событие и ответ.
WAITING: dict = {}
#: Сообщения соседей, по очереди: канал ждёт быстрого ответа, считаем в потоке.
INBOX: "queue.Queue[Tuple[int, bytes]]" = queue.Queue()
#: Одна генерация за раз: конвейер общий для всех вызовов реплики.
BUSY = threading.Lock()


def bounds(layers: int, ranks: int, rank: int) -> Tuple[int, int]:
    """Слои ранга: [начало, конец). Остаток от деления достаётся последним."""
    return rank * layers // ranks, (rank + 1) * layers // ranks


# ------------------------------------------------------------ канал
def send(rank: int, head: dict, tensor=None) -> None:
    """Сообщение рангу `rank` через канал агента: строка JSON и, если есть,
    тензор после перевода строки."""
    body = json.dumps(head, ensure_ascii=False).encode() + b"\n"
    if tensor is not None:
        buffer = io.BytesIO()
        ENGINE["torch"].save(tensor.detach().contiguous().cpu(), buffer)
        body += buffer.getvalue()
    request = urllib.request.Request(
        f"{CHANNEL}/send", data=body, method="POST",
        headers={"Content-Type": "application/octet-stream", "X-Looma-Task": TASK,
                 "X-Looma-To-Rank": str(rank)})
    with urllib.request.urlopen(request, timeout=30) as answer:
        if answer.status != 202:
            raise RuntimeError(f"канал агента ответил {answer.status}")


def unpack(body: bytes) -> Tuple[dict, Optional[bytes]]:
    head, _, rest = body.partition(b"\n")
    return json.loads(head), (rest or None)


def tensor_of(raw: bytes):
    torch = ENGINE["torch"]
    # Точность у рангов одна (поле dtype модели), но ранг на процессоре берёт
    # float32 при auto: состояния приводятся к точности своих слоёв.
    return torch.load(io.BytesIO(raw), weights_only=True).to(ENGINE["device"],
                                                             dtype=ENGINE["dtype"])


# ------------------------------------------------------------ модель
def load() -> None:
    """Скачать веса, оставить свою долю слоёв и перенести её на карту."""
    import torch
    import transformers
    from transformers import AutoModelForCausalLM, AutoTokenizer

    if not REPO:
        raise RuntimeError("репозиторий весов не назван: модель не задала LOOMA_MODEL")
    if torch.cuda.is_available():
        device = "cuda"
    elif getattr(torch.backends, "mps", None) is not None and torch.backends.mps.is_available():
        device = "mps"
    else:
        device = "cpu"
    wanted = str(OPTIONS.get("dtype") or "auto")
    dtype = getattr(torch, wanted, None) if wanted != "auto" else None
    if dtype is None:
        dtype = torch.float32 if device == "cpu" else torch.float16
    STATE.update(stage=f"скачиваю {REPO}", device=device)
    recent = tuple(int(p) for p in transformers.__version__.split(".")[:2]) >= (4, 56)
    precision = {"dtype": dtype} if recent else {"torch_dtype": dtype}
    started = time.time()
    for attempt in range(1, DOWNLOAD_ATTEMPTS + 1):
        try:
            tokenizer = AutoTokenizer.from_pretrained(REPO, revision=REVISION) if RANK == 0 else None
            model = AutoModelForCausalLM.from_pretrained(REPO, revision=REVISION,
                                                         low_cpu_mem_usage=True, **precision)
            break
        except OSError as exc:              # сеть или диск: стоит попробовать ещё
            if attempt == DOWNLOAD_ATTEMPTS:
                raise
            print(f"layers: веса не скачались ({exc}); попытка {attempt + 1}", flush=True)
            time.sleep(5 * attempt)
    body = model.model
    total = len(body.layers)
    if total < SIZE:
        raise RuntimeError(f"у модели слоёв {total}, а рангов {SIZE}: на ранг не хватает слоя")
    start, end = bounds(total, SIZE, RANK)
    body.layers = torch.nn.ModuleList(list(body.layers)[start:end])
    if RANK != LAST:
        # Итоговая нормировка и выход модели нужны только последнему рангу.
        body.norm = torch.nn.Identity()
        model.lm_head = torch.nn.Identity()
    if RANK != 0:
        # Таблица токенов нужна только рангу 0: остальные получают состояния.
        # У моделей с общей таблицей входа и выхода `lm_head` держит её сам.
        body.embed_tokens = torch.nn.Embedding(1, model.config.hidden_size)
    model.to(device=device, dtype=dtype).eval()
    eos = model.generation_config.eos_token_id if model.generation_config else None
    ENGINE.update(torch=torch, tokenizer=tokenizer, model=model, device=device, dtype=dtype,
                  eos=set(eos if isinstance(eos, list) else [eos] if eos is not None else []))
    STATE.update(ready=True, stage="готов", layers=f"{start}–{end - 1} из {total}")
    print(f"layers: ранг {RANK} из {SIZE}, слои {start}–{end - 1} из {total} на {device}, "
          f"{time.time() - started:.0f} с", flush=True)


def forward(*, ids=None, hidden=None):
    """Свои слои: от токенов (ранг 0) или от состояний предыдущего ранга."""
    torch = ENGINE["torch"]
    model = ENGINE["model"]
    with torch.inference_mode():
        if ids is not None:
            out = model.model(input_ids=ids, use_cache=False).last_hidden_state
        else:
            out = model.model(inputs_embeds=hidden, use_cache=False).last_hidden_state
        if RANK == LAST:
            return model.lm_head(out[:, -1, :]).float()
        return out


def pick(logits, temperature: float, top_p: float) -> int:
    """Следующий токен: самый вероятный или выборка, как просит запрос."""
    torch = ENGINE["torch"]
    if temperature <= 0:
        return int(logits.argmax(dim=-1)[0])
    probs = torch.softmax(logits / temperature, dim=-1)[0]
    ordered, index = torch.sort(probs, descending=True)
    keep = torch.cumsum(ordered, dim=0) - ordered < top_p
    ordered = ordered * keep
    chosen = torch.multinomial(ordered / ordered.sum(), 1)
    return int(index[chosen])


# ------------------------------------------------------------ ранги после 0
def work() -> None:
    """Сообщения соседей по очереди: состояния, токены, готовность."""
    while True:
        sender, body = INBOX.get()
        head: dict = {}
        try:
            head, raw = unpack(body)
            handle(sender, head, raw)
        except Exception as exc:                  # noqa: BLE001: причина рангу 0 и в лог
            print(f"layers: ранг {RANK}: сообщение от ранга {sender} не обработано: "
                  f"{type(exc).__name__}: {exc}", flush=True)
            if RANK != 0 and "job" in head:
                try:
                    send(0, {"kind": "error", "job": head["job"], "step": head.get("step"),
                             "why": f"ранг {RANK}: {type(exc).__name__}: {exc}"})
                except Exception:                 # noqa: BLE001: канала нет, ждать нечего
                    pass


def handle(sender: int, head: dict, raw: Optional[bytes]) -> None:
    kind = head.get("kind")
    if kind == "ready" and RANK == 0:
        PEERS.add(int(head.get("rank", sender)))
    elif kind in ("token", "error") and RANK == 0:
        waiting = WAITING.get((head.get("job"), head.get("step")))
        if waiting is not None:
            waiting["answer"] = head
            waiting["done"].set()
    elif kind == "hidden" and RANK != 0:
        while not STATE["ready"]:
            time.sleep(0.2)
        out = forward(hidden=tensor_of(raw))
        if RANK == LAST:
            token = pick(out, float(head.get("temperature", 0)), float(head.get("top_p", 1)))
            send(0, {"kind": "token", "job": head["job"], "step": head["step"], "token": token})
        else:
            send(RANK + 1, head, out)


def announce() -> None:
    """Ранги после 0 сообщают ему, что загрузили свою долю, пока живы."""
    while True:
        if STATE["ready"] and CHANNEL:
            try:
                send(0, {"kind": "ready", "rank": RANK})
            except Exception as exc:              # noqa: BLE001: ранг 0 ещё не слушает
                print(f"layers: ранг 0 пока не принял готовность: {exc}", flush=True)
        time.sleep(READY_EVERY_S)


# ------------------------------------------------------------ ранг 0
def text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(str(part.get("text") or "") for part in content
                       if isinstance(part, dict) and part.get("type") in (None, "text"))
    return ""


def prompt_ids(messages: list):
    tokenizer = ENGINE["tokenizer"]
    clean = [{"role": str(m.get("role") or "user"), "content": text_of(m.get("content"))}
             for m in messages if isinstance(m, dict)]
    if getattr(tokenizer, "chat_template", None):
        encoded = tokenizer.apply_chat_template(clean, add_generation_prompt=True,
                                                return_tensors="pt", return_dict=True)
        ids = encoded["input_ids"]
    else:
        plain = "\n".join(f"{m['role']}: {m['content']}" for m in clean) + "\nassistant:"
        ids = tokenizer(plain, return_tensors="pt")["input_ids"]
    return ids.to(ENGINE["device"])


def next_token(job: str, step: int, ids, temperature: float, top_p: float) -> int:
    """Один шаг конвейера: свои слои, состояния дальше, токен от последнего."""
    if SIZE == 1:
        return pick(forward(ids=ids), temperature, top_p)
    waiting = {"done": threading.Event(), "answer": None}
    WAITING[(job, step)] = waiting
    try:
        send(1, {"kind": "hidden", "job": job, "step": step, "temperature": temperature,
                 "top_p": top_p}, forward(ids=ids))
        if not waiting["done"].wait(STEP_S):
            raise TimeoutError(f"последний ранг не вернул токен за {int(STEP_S)} с")
    finally:
        WAITING.pop((job, step), None)
    answer = waiting["answer"]
    if answer.get("kind") == "error":
        raise RuntimeError(answer.get("why") or "ранг не посчитал свои слои")
    return int(answer["token"])


def generate(messages: list, params: dict, on_text=None) -> dict:
    torch = ENGINE["torch"]
    tokenizer = ENGINE["tokenizer"]
    with BUSY:
        ids = prompt_ids(messages)
        asked = int(ids.shape[-1])
        job = uuid.uuid4().hex
        made: list = []
        shown = ""
        finish = "length"
        for step in range(params["max_new_tokens"]):
            token = next_token(job, step, ids, params["temperature"], params["top_p"])
            if token in ENGINE["eos"]:
                finish = "stop"
                break
            made.append(token)
            ids = torch.cat([ids, torch.tensor([[token]], device=ids.device)], dim=-1)
            text = tokenizer.decode(made, skip_special_tokens=True)
            if on_text is not None and len(text) > len(shown) and not text.endswith("�"):
                on_text(text[len(shown):])
                shown = text
        text = tokenizer.decode(made, skip_special_tokens=True)
        if on_text is not None and len(text) > len(shown):
            on_text(text[len(shown):])
        return {"text": text, "prompt_tokens": asked, "completion_tokens": len(made),
                "finish": finish}


def limits(body: dict) -> dict:
    asked = body.get("max_completion_tokens") or body.get("max_tokens") or MAX_TOKENS
    temperature = body.get("temperature")
    temperature = 0.7 if temperature is None else max(0.0, min(2.0, float(temperature)))
    top_p = body.get("top_p")
    return {"max_new_tokens": max(1, min(MAX_TOKENS, int(asked))), "temperature": temperature,
            "top_p": 1.0 if top_p is None else max(0.01, min(1.0, float(top_p)))}


def usage_of(made: dict) -> dict:
    return {"prompt_tokens": made["prompt_tokens"], "completion_tokens": made["completion_tokens"],
            "total_tokens": made["prompt_tokens"] + made["completion_tokens"]}


def whole() -> bool:
    """Реплика готова: своя доля загружена, остальные ранги сообщили о своей."""
    return STATE["ready"] and (RANK != 0 or PEERS >= set(range(1, SIZE)))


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

    def _chunk(self, data: str) -> None:
        raw = data.encode()
        self.wfile.write(f"{len(raw):X}\r\n".encode() + raw + b"\r\n")
        self.wfile.flush()

    def _event(self, body: dict) -> None:
        self._chunk(f"data: {json.dumps(body, ensure_ascii=False)}\n\n")

    def do_GET(self) -> None:                     # noqa: N802
        if self.path != "/health":
            self._json(404, {"error": {"message": "нет такого адреса"}})
            return
        about = {"model": MODEL_ID, "rank": RANK, "ranks": SIZE, "layers": STATE["layers"],
                 "device": STATE["device"]}
        if whole():
            self._json(200, {"status": "ok", **about})
        else:
            waiting = sorted(set(range(1, SIZE)) - PEERS) if RANK == 0 else []
            stage = STATE["stage"] if not STATE["ready"] else \
                "жду ранги " + ", ".join(str(r) for r in waiting)
            self._json(503, {"status": "loading", "stage": stage, **about})

    def do_POST(self) -> None:                    # noqa: N802
        if self.path == "/looma/message":
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            INBOX.put((int(self.headers.get("X-Looma-From-Rank") or -1), body))
            self._json(202, {})
            return
        if self.path != "/v1/chat/completions" or RANK != 0:
            self._json(404, {"error": {"message": "нет такого адреса"}})
            return
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            messages = body["messages"]
            params = limits(body)
        except (ValueError, KeyError, TypeError):
            self._json(400, {"error": {"message": "нужен JSON с полем messages"}})
            return
        if not whole():
            self._json(503, {"error": {"message": "реплика ещё не собрана: "
                                                  f"{STATE['stage']}"}})
            return
        head = {"id": f"chatcmpl-{uuid.uuid4().hex}", "created": int(time.time()),
                "model": MODEL_ID}
        if not body.get("stream"):
            try:
                made = generate(messages, params)
            except (RuntimeError, TimeoutError, OSError) as exc:
                self._json(504 if isinstance(exc, TimeoutError) else 500,
                           {"error": {"message": str(exc)}})
                return
            self._json(200, {**head, "object": "chat.completion", "usage": usage_of(made),
                             "choices": [{"index": 0, "finish_reason": made["finish"],
                                          "message": {"role": "assistant",
                                                      "content": made["text"]}}]})
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        chunk = {**head, "object": "chat.completion.chunk"}
        try:
            made = generate(messages, params, on_text=lambda piece: self._event(
                {**chunk, "choices": [{"index": 0, "delta": {"content": piece},
                                       "finish_reason": None}]}))
            self._event({**chunk, "usage": usage_of(made),
                         "choices": [{"index": 0, "delta": {}, "finish_reason": made["finish"]}]})
        except (RuntimeError, TimeoutError, OSError) as exc:
            self._event({"error": {"message": str(exc)}})
        self._chunk("data: [DONE]\n\n")
        self._chunk("")


def boot() -> None:
    try:
        load()
    except Exception as exc:                      # noqa: BLE001: причина идёт в лог задачи
        print(f"layers: ранг {RANK} не загрузился: {type(exc).__name__}: {exc}", flush=True)
        os._exit(1)


def main() -> None:
    port = int(os.environ.get("LOOMA_SERVE_PORT") or 8000)
    # Порт слушаем сразу, веса грузим рядом: площадка видит, что ранг жив и грузится.
    threading.Thread(target=boot, daemon=True).start()
    threading.Thread(target=work, daemon=True).start()
    if RANK != 0:
        threading.Thread(target=announce, daemon=True).start()
    print(f"layers: ранг {RANK} из {SIZE} на порту {port}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
