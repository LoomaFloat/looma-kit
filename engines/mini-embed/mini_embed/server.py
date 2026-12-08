"""Движок эмбеддингов и rerank на небольшой модели с HuggingFace.

Показывает договор двух языков площадки (`kinds: [embedding, rerank]`):

- `POST /v1/embeddings` в формате OpenAI: `input` строкой или списком строк,
  по желанию `encoding_format` (`float` или `base64`: так шлют SDK OpenAI и
  kit), `dimensions` и `input_type` (`query` или `document`). Ответ
  `{"data": [{"index", "embedding"}], "usage": {"prompt_tokens",
  "total_tokens"}}`: по `usage` площадка считает токены;
- `POST /v1/rerank` в формате Jina и Cohere: `query`, `documents` строками или
  `{"text"}`, по желанию `top_n` и `return_documents`. Ответ `{"results":
  [{"index", "relevance_score"}], "usage"}` по убыванию оценки. Оценка здесь
  означает близость векторов запроса и документа; настоящий rerank-кросс-энкодер
  отвечает тем же форматом;
- веса приходят в `LOOMA_MODEL` (репозиторий) и `LOOMA_MODEL_REVISION`
  (закреплённый коммит); `GET /health` отвечает 503, пока модель грузится.

Вектор: среднее по токенам последнего слоя кодировщика, нормированное.

    LOOMA_SERVE_PORT=8000 LOOMA_MODEL=intfloat/multilingual-e5-small \\
        python -m mini_embed.server
"""

from __future__ import annotations

import base64
import json
import math
import os
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

# Загрузчик xet на части машин обрывает большие закачки; обычный HTTP надёжнее.
os.environ.setdefault("HF_HUB_DISABLE_XET", "1")

MODEL_ID = os.environ.get("LOOMA_MODEL_ID", "mini-embed")
REPO = os.environ.get("LOOMA_MODEL", "")
REVISION = os.environ.get("LOOMA_MODEL_REVISION", "").strip() or None
OPTIONS = json.loads(os.environ.get("LOOMA_ENGINE_OPTIONS") or "{}")
PREFIX = {"query": str(OPTIONS.get("query_prefix", "query: ")),
          "document": str(OPTIONS.get("document_prefix", "passage: "))}
MAX_LENGTH = max(16, min(8192, int(OPTIONS.get("max_length") or 512)))
#: Сколько текстов в одном запросе.
MAX_INPUTS = 256
BATCH = 32
DOWNLOAD_ATTEMPTS = 3

STATE = {"ready": False, "stage": "запуск", "device": ""}
ENGINE: dict = {}
BUSY = threading.Lock()


def load() -> None:
    """Скачать веса и поднять кодировщик."""
    import torch
    from transformers import AutoModel, AutoTokenizer

    if not REPO:
        raise RuntimeError("репозиторий весов не назван: модель не задала LOOMA_MODEL")
    if torch.cuda.is_available():
        device = "cuda"
    elif getattr(torch.backends, "mps", None) is not None and torch.backends.mps.is_available():
        device = "mps"
    else:
        device = "cpu"
    STATE.update(stage=f"скачиваю и загружаю {REPO}", device=device)
    print(f"mini-embed: {REPO} на {device}", flush=True)
    started = time.time()
    for attempt in range(1, DOWNLOAD_ATTEMPTS + 1):
        try:
            tokenizer = AutoTokenizer.from_pretrained(REPO, revision=REVISION)
            model = AutoModel.from_pretrained(REPO, revision=REVISION)
            break
        except OSError as exc:
            if attempt == DOWNLOAD_ATTEMPTS:
                raise
            print(f"mini-embed: веса не скачались ({exc}); попытка {attempt + 1}", flush=True)
            time.sleep(5 * attempt)
    model.to(device).eval()
    ENGINE.update(torch=torch, tokenizer=tokenizer, model=model, device=device)
    STATE.update(ready=True, stage="готов")
    print(f"mini-embed: модель готова за {time.time() - started:.0f} с", flush=True)


def encode(texts: list) -> tuple:
    """Векторы текстов (нормированные) и число токенов всех текстов."""
    torch, tokenizer, model = ENGINE["torch"], ENGINE["tokenizer"], ENGINE["model"]
    vectors, tokens = [], 0
    with torch.inference_mode():
        for start in range(0, len(texts), BATCH):
            batch = tokenizer(texts[start:start + BATCH], padding=True, truncation=True,
                              max_length=MAX_LENGTH, return_tensors="pt").to(ENGINE["device"])
            mask = batch["attention_mask"]
            tokens += int(mask.sum())
            hidden = model(**batch).last_hidden_state
            summed = (hidden * mask.unsqueeze(-1)).sum(dim=1)
            mean = summed / mask.sum(dim=1, keepdim=True).clamp(min=1)
            mean = torch.nn.functional.normalize(mean, dim=-1)
            vectors.extend(mean.float().cpu().tolist())
    return vectors, tokens


def shorten(vector: list, dimensions) -> list:
    """Укоротить вектор до `dimensions` и нормировать заново."""
    if not dimensions:
        return vector
    cut = vector[:int(dimensions)]
    norm = math.sqrt(sum(v * v for v in cut)) or 1.0
    return [v / norm for v in cut]


def as_base64(vector: list) -> str:
    return base64.b64encode(struct.pack(f"<{len(vector)}f", *vector)).decode()


def texts_of(value) -> list:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list) and value and all(isinstance(v, str) for v in value):
        return list(value)
    raise ValueError("input: строка или список строк")


def documents_of(value) -> list:
    out = []
    for item in value if isinstance(value, list) else []:
        if isinstance(item, str):
            out.append(item)
        elif isinstance(item, dict) and isinstance(item.get("text"), str):
            out.append(item["text"])
        else:
            raise ValueError("documents: строки или {\"text\": …}")
    if not out:
        raise ValueError("documents: непустой список")
    return out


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
        if urlsplit(self.path).path != "/health":
            self._error(404, "нет такого адреса")
        elif STATE["ready"]:
            self._json(200, {"status": "ok", "model": MODEL_ID, "device": STATE["device"]})
        else:
            self._json(503, {"status": "loading", "stage": STATE["stage"]})

    def do_POST(self) -> None:                    # noqa: N802
        path = urlsplit(self.path).path
        if path not in ("/v1/embeddings", "/v1/rerank"):
            self._error(404, "нет такого адреса")
            return
        if not STATE["ready"]:
            self._error(503, f"модель ещё грузится: {STATE['stage']}")
            return
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            if not isinstance(body, dict):
                raise ValueError("нужен JSON-объект")
            answer = self.embeddings(body) if path == "/v1/embeddings" else self.rerank(body)
        except ValueError as exc:
            self._error(400, str(exc))
            return
        except Exception as exc:                  # noqa: BLE001 — ошибка модели клиенту
            self._error(500, f"модель не посчитала: {exc}")
            return
        self._json(200, answer)

    def embeddings(self, body: dict) -> dict:
        texts = texts_of(body.get("input"))
        if len(texts) > MAX_INPUTS:
            raise ValueError(f"input: не больше {MAX_INPUTS} текстов за запрос")
        # Без input_type текст считается документом: так индексируют.
        prefix = PREFIX["query"] if body.get("input_type") == "query" else PREFIX["document"]
        fmt = str(body.get("encoding_format") or "float")
        if fmt not in ("float", "base64"):
            raise ValueError("encoding_format: float или base64")
        with BUSY:
            vectors, tokens = encode([prefix + t for t in texts])
        data = []
        for index, vector in enumerate(vectors):
            vector = shorten(vector, body.get("dimensions"))
            data.append({"object": "embedding", "index": index,
                         "embedding": as_base64(vector) if fmt == "base64" else vector})
        return {"object": "list", "model": MODEL_ID, "data": data,
                "usage": {"prompt_tokens": tokens, "total_tokens": tokens}}

    def rerank(self, body: dict) -> dict:
        query = body.get("query")
        if not isinstance(query, str) or not query.strip():
            raise ValueError("query: непустая строка")
        documents = documents_of(body.get("documents"))
        if len(documents) > MAX_INPUTS:
            raise ValueError(f"documents: не больше {MAX_INPUTS}")
        with BUSY:
            vectors, tokens = encode([PREFIX["query"] + query]
                                     + [PREFIX["document"] + d for d in documents])
        asked = vectors[0]
        scores = [sum(a * b for a, b in zip(asked, vector)) for vector in vectors[1:]]
        order = sorted(range(len(documents)), key=lambda i: scores[i], reverse=True)
        top_n = body.get("top_n")
        if top_n:
            order = order[:int(top_n)]
        results = []
        for index in order:
            row = {"index": index, "relevance_score": round(scores[index], 6)}
            if body.get("return_documents"):
                row["document"] = {"text": documents[index]}
            results.append(row)
        return {"model": MODEL_ID, "results": results,
                "usage": {"prompt_tokens": tokens, "total_tokens": tokens}}


def boot() -> None:
    try:
        load()
    except Exception as exc:                      # noqa: BLE001 — причина в лог реплики
        STATE.update(stage=f"не загрузилась: {exc}")
        print(f"mini-embed: модель не загрузилась: {exc}", flush=True)
        raise


def main() -> None:
    port = int(os.environ["LOOMA_SERVE_PORT"])
    # Порт слушаем сразу, модель грузим рядом: площадка видит, что служба жива
    # и ещё грузится.
    threading.Thread(target=boot, daemon=True).start()
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
