"""Клиент API Looma Float: модели для кода сервиса, сервисы для CLI и MCP.

    from loomafloat import Looma

    looma = Looma()        # ключ и адрес — из окружения или `looma login`
    text = looma.chat("nvidia/Qwen3.8-Flash-Next-NVFP4", "Привет!")
    png = looma.image("Qwen/Qwen-Image-2.1", "рыжий кот в скафандре")[0]
    vectors = looma.embed("BAAI/bge-m3", ["первый кусок", "второй кусок"], input_type="document")
    best = looma.rerank("BAAI/bge-reranker-v2-m3", "вопрос", ["кусок 1", "кусок 2"], top_n=1)
    mp4 = looma.video("MiniMaxAI/MiniMax-H3", "A red fox in a snowy forest", quality="fast").content()
    answer = looma.run("anna/solver", "/tasks", body=b"...")          # модель со своим API
    job = looma.run("anna/solver", "/render", body={"frames": 240}, wait=False)
    result = job.wait().content()                                      # долгое вычисление

Внутри процесса сервиса ключ — `LOOMA_APP_TOKEN`, адрес — `LOOMA_API_URL`:
платформа кладёт их сама, `Looma()` находит их без настроек.

Клиент маркетплейса — заголовок `X-Looma-Client` запроса к сервису
(`client_of(headers)`). Вызовы для него — `looma.for_client(ref).chat(…)`:
они записываются на клиента; событие для учёта — `looma.charge("answer", ref)`.

Действовать в каталоге человека (раздел `account` в looma.yaml): с его
согласия шлюз кладёт в запрос ключ человека (`person_of(headers)`), и
`looma.for_person(ключ).recipes.add(…)` заводит черновик у него. Ключа нет —
ведите человека на `consent_url("/куда-вернуться")`.
"""

from __future__ import annotations

import base64
import json
import mimetypes
import os
import struct
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Callable, Dict, Iterable, Iterator, List, Optional, Union

from loomafloat import config
from loomafloat.http import (ACCOUNT_KEY_HEADER, Bearer, LoomaError, get_json, open_stream, request,
                              send_json)

ImageInput = Union[str, Path, bytes]
#: Сколько ждать изображение или чат: спящую модель будит первый запрос — минуты.
CALL_TIMEOUT_S = 900.0


def _data_url(item: ImageInput) -> str:
    """Изображение для правки: ссылка http(s) как есть, файл или байты — data-URL."""
    if isinstance(item, str) and item.startswith(("http://", "https://", "data:")):
        return item
    if isinstance(item, (str, Path)):
        path = Path(item)
        data = path.read_bytes()
        kind = mimetypes.guess_type(path.name)[0] or "image/png"
    else:
        data, kind = bytes(item), "image/png"
    return f"data:{kind};base64,{base64.b64encode(data).decode()}"


def _q(name: str) -> str:
    return urllib.parse.quote(str(name), safe="")


class Video:
    """Задание на видео: статус, ожидание, файл."""

    def __init__(self, looma: "Looma", doc: dict) -> None:
        self.looma = looma
        self.doc = doc

    @property
    def id(self) -> str:
        return self.doc["id"]

    @property
    def status(self) -> str:
        return self.doc.get("status", "")

    def refresh(self) -> "Video":
        self.doc = get_json(self.looma.url(f"/v1/videos/{self.id}"), key=self.looma.key)
        return self

    def wait(self, *, poll_s: float = 15.0, timeout_s: float = 3 * 3600.0) -> "Video":
        deadline = time.monotonic() + timeout_s
        if self.status not in ("completed", "failed", "cancelled"):
            self.refresh()              # могло досчитаться, пока вызывающий был занят
        while self.status not in ("completed", "failed", "cancelled"):
            if time.monotonic() > deadline:
                raise LoomaError(0, f"видео {self.id} не готово за {timeout_s:.0f} с")
            time.sleep(poll_s)
            self.refresh()
        if self.status != "completed":
            error = self.doc.get("error")
            why = error.get("message") if isinstance(error, dict) else error
            raise LoomaError(0, f"видео {self.id}: {self.status}" + (f" — {why}" if why else ""))
        return self

    def content(self) -> bytes:
        """mp4 — когда готово (ждёт, если ещё нет)."""
        if self.status != "completed":
            self.wait()
        return self.looma.download(f"/v1/videos/{self.id}/content")

    def save(self, path: Union[str, Path]) -> Path:
        target = Path(path)
        target.write_bytes(self.content())
        return target


#: Адрес согласия на адресе сервиса: его держит шлюз площадки.
CONSENT_PATH = "/.looma/consent"


def _header(headers, name: str) -> Optional[str]:
    if headers is None:
        return None
    for variant in (name, name.lower()):
        value = headers.get(variant) if hasattr(headers, "get") else None
        if value:
            return str(value).strip()
    if isinstance(headers, dict):
        found = {k.lower(): v for k, v in headers.items()}.get(name.lower())
        if found:
            return str(found).strip()
    return None


def person_of(headers) -> Optional[str]:
    """Ключ человека из заголовков запроса к сервису (`X-Looma-Account-Key`):
    шлюз кладёт его, когда человек разрешил сервису действовать в своём
    каталоге. Живёт десять минут, свежий приходит с каждым запросом. None —
    согласия нет (или человек не вошёл): ведите его на `consent_url()`."""
    return _header(headers, ACCOUNT_KEY_HEADER)


def rights_of(headers) -> List[str]:
    """Права, которые человек дал сервису (`X-Looma-Account-Rights`)."""
    return (_header(headers, "X-Looma-Account-Rights") or "").split()


def consent_url(next_path: str = "/") -> str:
    """Куда отправить человека за согласием: страница площадки, потом обратно
    на `next_path` этого сервиса. Адрес относительный, на адресе сервиса."""
    return f"{CONSENT_PATH}?{urllib.parse.urlencode({'next': next_path or '/'})}"


def client_of(headers) -> Optional[str]:
    """Клиент маркетплейса из заголовков запроса к сервису (`X-Looma-Client`,
    его ставит шлюз платформы); None — пришёл не клиент маркетплейса."""
    if headers is None:
        return None
    for name in ("X-Looma-Client", "x-looma-client"):
        value = headers.get(name) if hasattr(headers, "get") else None
        if value:
            return str(value).strip()
    if isinstance(headers, dict):
        found = {k.lower(): v for k, v in headers.items()}.get("x-looma-client")
        return str(found).strip() if found else None
    return None


class Answer:
    """Ответ модели со своим API: статус, заголовки и тело как их отдала служба."""

    def __init__(self, status: int, headers: dict, content: bytes) -> None:
        self.status = status
        self.headers = {str(k).lower(): v for k, v in (headers or {}).items()}
        self.content = content

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", errors="replace")

    def json(self):
        return json.loads(self.content or b"null")

    def __repr__(self) -> str:
        return f"<Answer {self.status}, {len(self.content)} байт>"


class Job:
    """Задание площадки (`/v1/jobs`): долгий вызов модели со своим API и
    другие задания. Статусы: queued, running, succeeded, failed, cancelled."""

    DONE = ("succeeded", "failed", "cancelled")

    def __init__(self, looma: "Looma", doc: dict) -> None:
        self.looma = looma
        self.doc = doc

    @property
    def id(self) -> str:
        return self.doc["id"]

    @property
    def status(self) -> str:
        return self.doc.get("status", "")

    @property
    def progress(self) -> Optional[int]:
        return self.doc.get("progress")

    def refresh(self) -> "Job":
        self.doc = get_json(self.looma.url(f"/v1/jobs/{_q(self.id)}"), key=self.looma.key)
        return self

    def wait(self, *, poll_s: float = 10.0, timeout_s: float = 24 * 3600.0) -> "Job":
        """Дождаться конца. Отказ службы (статус 400 и выше) — не ошибка
        задания: его тело тоже результат, смотрите `result["status"]`."""
        deadline = time.monotonic() + timeout_s
        if self.status not in self.DONE:
            self.refresh()
        while self.status not in self.DONE:
            if time.monotonic() > deadline:
                raise LoomaError(0, f"задание {self.id} не готово за {timeout_s:.0f} с")
            time.sleep(poll_s)
            self.refresh()
        if self.status != "succeeded" and not (self.doc.get("result") or {}).get("url"):
            error = self.doc.get("error")
            why = error.get("message") if isinstance(error, dict) else error
            raise LoomaError(0, f"задание {self.id}: {self.status}" + (f" — {why}" if why else ""))
        return self

    def content(self) -> bytes:
        """Тело итогового ответа службы (ждёт, если задание ещё идёт)."""
        if self.status not in self.DONE:
            self.wait()
        # Изображение и видео отдаются своим адресом (`result.url`), ответ
        # службы — `/v1/jobs/{id}/content`.
        url = (self.doc.get("result") or {}).get("url") or ""
        where = url if self.doc.get("type") in ("image", "video") and url \
            else f"/v1/jobs/{_q(self.id)}/content"
        return self.looma.download(where)

    def save(self, path: Union[str, Path]) -> Path:
        target = Path(path)
        target.write_bytes(self.content())
        return target

    def cancel(self) -> "Job":
        _s, _h, body = request("DELETE", self.looma.url(f"/v1/jobs/{_q(self.id)}"),
                               key=self.looma.key)
        if body:
            self.doc = json.loads(body)
        return self

    @property
    def outputs(self) -> List[dict]:
        """Выходы файлами (`result.outputs`), если служба отдала несколько
        файлов: номер, имя, тип, размер и поля службы (у ComfyUI — узел)."""
        return list((self.doc.get("result") or {}).get("outputs") or [])

    def output(self, index: int) -> bytes:
        """Выход файлом по номеру (ждёт, если задание ещё идёт)."""
        if self.status not in self.DONE:
            self.wait()
        return self.looma.download(f"/v1/jobs/{_q(self.id)}/outputs/{int(index)}")

    def save_outputs(self, folder: Union[str, Path]) -> List[Path]:
        """Все выходы файлами в папку: `<номер>_<узел>_<имя>` у ComfyUI,
        `<номер>_<имя>` у других движков."""
        target = Path(folder)
        target.mkdir(parents=True, exist_ok=True)
        saved = []
        for item in self.outputs:
            name = Path(str(item.get("filename") or f"file{item['index']}")).name
            node = f"{item['node']}_" if item.get("node") else ""
            path = target / f"{item['index']}_{node}{name}"
            path.write_bytes(self.output(item["index"]))
            saved.append(path)
        return saved


class Looma:
    def __init__(self, api_url: Optional[str] = None, key: Optional[str] = None,
                 client: Optional[str] = None) -> None:
        self.base = config.api_url(api_url)
        self.key = config.api_key(key)
        #: Клиент маркетплейса, для которого делаются вызовы моделей.
        self.client = client
        self.apps = Apps(self)
        self.entries = Entries(self)
        self.engines = Engines(self)
        self.nodes = Nodes(self)
        self.comfy = Comfy(self)
        self.weights = Weights(self)
        self.recipes = Recipes(self)
        self.builds = Builds(self)
        self.access = Access(self)

    def for_client(self, client: Optional[str]) -> "Looma":
        """Те же ключ и адрес, вызовы моделей — для клиента `client`."""
        made = Looma(api_url=self.base, key=self.key, client=client)
        made.key = self.key
        return made

    def for_person(self, person: Optional[str]) -> "Looma":
        """Токен сервиса с ключом человека (`person_of(headers)`): `recipes`,
        `weights` и `entries` действуют в каталоге человека, записи помечены
        «сделано сервисом». Только черновики и, с правом publish, публикация.
        Из вызовов открыты только черновики рецептов человека (`chat`, `image`,
        `recipes.call` с `автор/рецепт@N`); модели и опубликованные рецепты зовут
        обычным `looma`."""
        if not person:
            raise LoomaError(403, "ключа человека нет: ведите его за согласием "
                                  f"({CONSENT_PATH}?next=…)")
        made = Looma(api_url=self.base, key=str(self.key), client=self.client)
        made.key = Bearer(str(self.key), person)
        return made

    def _headers(self) -> dict:
        return {"X-Looma-Client": self.client} if self.client else {}

    def charge(self, event: str, client: Optional[str] = None, *, quantity: float = 1,
               id: Optional[str] = None) -> dict:
        """Отметить событие сервиса (из раздела events looma.yaml) для
        клиента маркетплейса. `id` — чтобы повтор не записался дважды."""
        client = client or self.client
        if not client:
            raise LoomaError(400, "charge: какой клиент? Его даёт client_of(заголовки запроса)")
        payload = {"client": client, "event": event, "quantity": quantity}
        if id:
            payload["id"] = id
        return send_json("POST", self.url("/v1/charge"), payload, key=self.key)

    def url(self, path: str) -> str:
        return self.base + path

    def download(self, path: str) -> bytes:
        """Файл результата: API отвечает ссылкой на хранилище (подписанной,
        на час) — за ней идём без ключа: он нужен только API."""
        status, head, body = request("GET", self.url(path), key=self.key, follow=False,
                                     timeout=CALL_TIMEOUT_S)
        location = {k.lower(): v for k, v in head.items()}.get("location")
        if 300 <= status < 400 and location:
            _s, _h, body = request("GET", location, timeout=CALL_TIMEOUT_S)
        return body

    # ------------------------------------------------------------ модели
    def models(self, query: str = "") -> List[dict]:
        """Модели и рецепты каталога. `query` — имя, прежнее имя или адрес весов
        (`Qwen/Qwen3-8B`): одни веса — одна модель, её ищут до того, как
        заводить свою."""
        rows = get_json(self.url("/v1/models"), key=self.key)["data"]
        if not query:
            return rows
        wanted = query.strip().replace("https://huggingface.co/", "").strip("/").lower()
        return [m for m in rows if wanted in {str(m.get("id") or "").lower(),
                                              str(m.get("weights") or "").lower(),
                                              *(str(a).lower() for a in m.get("aliases") or [])}]

    @staticmethod
    def _chat_body(model: str, messages, params: dict) -> dict:
        body = {"model": model, **params}
        if messages is not None:
            if isinstance(messages, str):
                messages = [{"role": "user", "content": messages}]
            body["messages"] = list(messages)
        return body

    def chat(self, model: str, messages: Union[str, Iterable[dict], None] = None,
             **params) -> str:
        """Ответ модели текстом. `messages` — строка (одно сообщение
        пользователя) или список в формате OpenAI; прочее — как в OpenAI
        (`temperature`, `max_tokens`, …).

        Рецепт автора со своим входом зовут полями вместо сообщений:
        `looma.chat("anna/translate", input={"text": "…"})`.

        `build="looma/vllm"` закрепляет сборку модели: ответит только она (её
        реплика поднимется по спросу). Без него отвечает любая сборка модели;
        закреплять стоит, только когда нужно поведение именно этой сборки."""
        return self.chat_raw(model, messages, **params)["choices"][0]["message"]["content"]

    def chat_stream(self, model: str, messages: Union[str, Iterable[dict], None] = None,
                    **params) -> Iterator[str]:
        """Ответ кусками по мере генерации — для чатов, где текст печатается
        на глазах."""
        body = json.dumps({**self._chat_body(model, messages, params), "stream": True}).encode()
        answer = open_stream("POST", self.url("/v1/chat/completions"), key=self.key, body=body,
                             headers={"Content-Type": "application/json", **self._headers()},
                             timeout=CALL_TIMEOUT_S)
        with answer:
            for raw in answer:
                line = raw.strip()
                if not line.startswith(b"data:"):
                    continue
                data = line[5:].strip()
                if data == b"[DONE]":
                    return
                try:
                    doc = json.loads(data)
                except ValueError:
                    continue
                if doc.get("error"):
                    error = doc["error"]
                    raise LoomaError(0, error.get("message") if isinstance(error, dict)
                                     else str(error))
                for choice in doc.get("choices") or []:
                    piece = (choice.get("delta") or {}).get("content")
                    if piece:
                        yield piece

    def chat_raw(self, model: str, messages: Union[str, Iterable[dict], None] = None,
                 **params) -> dict:
        return send_json("POST", self.url("/v1/chat/completions"),
                         self._chat_body(model, messages, params),
                         key=self.key, timeout=CALL_TIMEOUT_S, headers=self._headers())

    def image(self, model: str, prompt: str = "", *,
              images: Optional[Iterable[ImageInput]] = None,
              n: int = 1, size: Optional[str] = None, **params) -> List[bytes]:
        """Изображения PNG байтами. С `images` (файлы, байты, ссылки) — правка по
        ним. Поля движка (`seed`, `num_inference_steps`, …) — как есть. Рецепту
        автора со своим входом вместо промпта шлют `input={…}`."""
        body = {"model": model, "prompt": prompt, "n": n, "response_format": "b64_json",
                **params}
        if size:
            body["size"] = size
        path = "/v1/images/generations"
        if images:
            body["images"] = [_data_url(item) for item in images]
            path = "/v1/images/edits"
        answer = send_json("POST", self.url(path), body, key=self.key, timeout=CALL_TIMEOUT_S,
                           headers=self._headers())
        return [base64.b64decode(item["b64_json"]) for item in answer["data"]]

    def embed(self, model: str, texts: Union[str, Iterable[str]], *,
              input_type: Optional[str] = None,
              dimensions: Optional[int] = None, build: str = "") -> List[List[float]]:
        """Векторы текстов по порядку; строка даёт список из одного вектора.
        `input_type`: `query` для поиска, `document` для индексации. Моделям e5 и
        Qwen3 нужны свои префиксы, их подставляет сервер. `dimensions` укорачивает
        вектор у моделей с Matryoshka (вектор перенормирован)."""
        body = {"model": model, "input": [texts] if isinstance(texts, str) else list(texts),
                # base64 вдвое легче чисел текстом; читаем так же, как SDK OpenAI.
                "encoding_format": "base64"}
        if input_type:
            body["input_type"] = input_type
        if dimensions:
            body["dimensions"] = dimensions
        if build:
            body["build"] = build
        answer = send_json("POST", self.url("/v1/embeddings"), body, key=self.key,
                           timeout=CALL_TIMEOUT_S, headers=self._headers())
        out = []
        for item in sorted(answer["data"], key=lambda d: d["index"]):
            raw = base64.b64decode(item["embedding"])
            out.append(list(struct.unpack(f"<{len(raw) // 4}f", raw)))
        return out

    def rerank(self, model: str, query: str, documents: Iterable[str], *,
               top_n: Optional[int] = None, build: str = "") -> List[dict]:
        """Документы по убыванию оценки: `{"index", "relevance_score"}`, где
        `index` указывает в `documents`. `top_n`: сколько лучших вернуть."""
        body = {"model": model, "query": query, "documents": list(documents),
                "return_documents": False}
        if top_n:
            body["top_n"] = top_n
        if build:
            body["build"] = build
        answer = send_json("POST", self.url("/v1/rerank"), body, key=self.key,
                           timeout=CALL_TIMEOUT_S, headers=self._headers())
        return answer["results"]

    def video(self, model: str, prompt: str = "", *, seconds: float = 5, wait: bool = False,
              **params) -> Video:
        """Задание на видео; `wait=True` — дождаться. Поля — как у
        `POST /v1/videos` (`quality`, `size`, `seed`, `conditions`, …). Рецепту
        автора со своим входом шлют `input={…}`."""
        doc = send_json("POST", self.url("/v1/videos"),
                        {"model": model, "prompt": prompt, "seconds": seconds, **params},
                        key=self.key, headers=self._headers())
        job = Video(self, doc)
        return job.wait() if wait else job

    def run(self, model: str, path: str = "/", *, method: str = "POST", body=None,
            headers: Optional[dict] = None, wait: bool = True,
            build: str = "") -> Union[Answer, Job]:
        """Вызов модели со своим API (движок с `kinds: [api]`): запрос уходит
        службе как есть, ответ возвращается как есть. `model` — `автор/модель`,
        `path` — путь у службы со строкой запроса. `body`: байты, строка или
        объект (уйдёт JSON).

        `wait=False` — долгое вычисление: площадка принимает запрос заданием
        (`Prefer: respond-async`) и доводит до конца сама; ответ — `Job`.
        `build` закрепляет сборку модели (заголовок `X-Looma-Build`)."""
        author, _, name = str(model).partition("/")
        if not author or not name:
            raise LoomaError(400, "model: автор/модель, например anna/solver")
        path = "/" + str(path or "/").lstrip("/")
        outgoing = {**self._headers(), **(headers or {})}
        data: Optional[bytes]
        if body is None:
            data = None
        elif isinstance(body, (bytes, bytearray)):
            data = bytes(body)
        elif isinstance(body, str):
            data = body.encode()
        else:
            data = json.dumps(body, ensure_ascii=False).encode()
            outgoing.setdefault("Content-Type", "application/json")
        if not wait:
            outgoing["Prefer"] = "respond-async"
        if build:
            outgoing["X-Looma-Build"] = build
        url = self.url(f"/v1/run/{_q(author)}/{_q(name)}{path}")
        status, head, content = request(method.upper(), url, key=self.key, body=data,
                                        headers=outgoing, timeout=CALL_TIMEOUT_S)
        if not wait and status == 202:
            return Job(self, json.loads(content))
        return Answer(status, head, content)

    def job_create(self, kind: str, body: dict) -> Job:
        """Задание любого вида (`POST /v1/jobs`): `image`, `video`, `run`,
        `recipe`; ответ сразу, результат потом (`Job.wait`, `Job.content`)."""
        return Job(self, send_json("POST", self.url("/v1/jobs"), {"type": kind, "input": body},
                                   key=self.key, timeout=120))

    def job(self, job_id: str) -> Job:
        """Задание по номеру: `run_…`, `cmp_…` и другие."""
        return Job(self, {"id": job_id}).refresh()

    def compute(self, engine: str, *, recipe: Optional[dict] = None, recipe_ref: str = "",
                inputs: Optional[dict] = None, files: Optional[Dict[str, str]] = None,
                wait: bool = True, poll_s: float = 2.0, timeout_s: float = 3600.0) -> Job:
        """Прежний вход на один выпуск kit: рецепт в теле вызова движку, который
        это объявил (`runs: true`), или движку площадки `looma/comfyui`. Рецепт —
        поля движка (`recipe`) или своя либо открытая запись рецепта
        (`recipe_ref`); у ComfyUI рецепт — `{graph, weights}` или
        `{graph, description}` (текст `*.comfy.yaml`), запись — рецепт-граф.
        `inputs` — входы вызова (у ComfyUI пусто: значения в самом графе);
        `files` — имя → номер файла из /v1/files (у ComfyUI имя — как граф
        называет входной файл). Считают общие реплики движка; вызов —
        задание `cmp_…`: `.wait()`, `.content()`, `.outputs`, `.save_outputs()`,
        `.cancel()`. Прошедший рецепт без изменений становится моделью.

        Прежний вход (`/v1/runs`), обёртка на один выпуск kit: рецепт в запросе
        ложится версией рабочего рецепта `автор/run-<движок>`. Вместо него —
        свой рецепт (`recipes.add`) и вызов его черновика (`recipes.call`)."""
        body: dict = {"engine": engine, "inputs": inputs or {}}
        if recipe_ref:
            body["recipe_ref"] = recipe_ref
        else:
            body["recipe"] = recipe or {}
        if files:
            body["files"] = files
        job = Job(self, send_json("POST", self.url("/v1/runs"), body, key=self.key,
                                  timeout=120))
        return job.wait(poll_s=poll_s, timeout_s=timeout_s) if wait else job

    def upload(self, path: Union[str, Path], *, purpose: str = "input") -> dict:
        """Положить файл в хранилище площадки (`/v1/files`): ответ с номером
        `id`. Его прикладывают к вызову (`compute(files={имя: id})`) и к
        заданиям; служба получает ссылку на файл."""
        path = Path(path)
        data = path.read_bytes()
        boundary = "looma" + uuid.uuid4().hex
        media = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"purpose\"\r\n\r\n"
                f"{purpose}\r\n--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
                f"filename=\"{path.name}\"\r\nContent-Type: {media}\r\n\r\n").encode() \
            + data + f"\r\n--{boundary}--\r\n".encode()
        _s, _h, answer = request("POST", self.url("/v1/files"), key=self.key, body=body,
                                 headers={"Content-Type":
                                          f"multipart/form-data; boundary={boundary}"},
                                 timeout=CALL_TIMEOUT_S)
        return json.loads(answer)

    def computes(self, limit: int = 20) -> List[dict]:
        """Свои вызовы прежней командой (`compute`), свежие первыми."""
        return (get_json(self.url(f"/v1/runs?limit={int(limit)}"), key=self.key) or {}) \
            .get("data") or []

    def income(self, period: str = "month") -> dict:
        """Доход автора за период (`week`, `month`, `all`): сервисы, свои
        модели, движки и узлы. Выплат пока нет: это учёт."""
        return get_json(self.url(f"/v1/income?period={_q(period)}"), key=self.key)

    def whoami(self) -> dict:
        return get_json(self.url("/api/me"), key=self.key)

    def hf_accounts(self) -> dict:
        """Подтверждённые аккаунты HuggingFace учётной записи: `{enabled,
        accounts: [{name, kind}], login_url}`. Модели на их весах — свои модели
        автора (цена, доход). Подтверждают входом через HuggingFace в браузере
        (`login_url`, нужна сессия кабинета)."""
        return get_json(self.url("/api/huggingface"), key=self.key)

    def hf_forget(self, name: str) -> dict:
        """Снять подтверждение аккаунта: модели на его весах вернутся площадке."""
        _s, _h, body = request("DELETE", self.url(f"/api/huggingface/{_q(name)}"), key=self.key)
        return json.loads(body or b"{}")


class Apps:
    """Сервисы автора — то, на чём стоят CLI `looma` и MCP."""

    def __init__(self, looma: Looma) -> None:
        self.looma = looma

    def _url(self, *parts: str) -> str:
        return self.looma.url("/v1/apps" + "".join(f"/{_q(p)}" for p in parts))

    def _get(self, *parts: str, query: str = ""):
        return get_json(self._url(*parts) + (f"?{query}" if query else ""), key=self.looma.key)

    def _post(self, *parts: str, payload=None):
        return send_json("POST", self._url(*parts), payload, key=self.looma.key)

    def list(self) -> List[dict]:
        return self._get()["data"]

    def get(self, app: str) -> dict:
        return self._get(app)

    def find(self, app: str) -> Optional[dict]:
        try:
            return self.get(app)
        except LoomaError as exc:
            if exc.status == 404:
                return None
            raise

    def create(self, name: str) -> dict:
        return send_json("POST", self._url(), {"name": name}, key=self.looma.key)

    def delete(self, app: str) -> dict:
        _s, _h, body = request("DELETE", self._url(app), key=self.looma.key)
        return json.loads(body) if body else {}

    # релизы
    def release(self, app: str, archive: bytes) -> dict:
        _s, _h, body = request("POST", self._url(app, "releases"), key=self.looma.key,
                               body=archive, timeout=600.0,
                               headers={"Content-Type": "application/gzip"})
        return json.loads(body)

    def releases(self, app: str) -> List[dict]:
        return self._get(app, "releases")["data"]

    def release_info(self, app: str, number: int) -> dict:
        return self._get(app, "releases", str(number))

    def release_log(self, app: str, number: int) -> str:
        _s, _h, body = request("GET", self._url(app, "releases", str(number), "log"),
                               key=self.looma.key)
        return body.decode(errors="replace")

    def wait_release(self, app: str, number: int, *, poll_s: Optional[float] = None,
                     timeout_s: float = 1800.0, on_poll=None) -> dict:
        if poll_s is None:
            poll_s = float(os.environ.get("LOOMA_POLL_S", "3") or 3)
        deadline = time.monotonic() + timeout_s
        while True:
            info = self.release_info(app, number)
            if info["status"] != "building":
                return info
            if time.monotonic() > deadline:
                raise LoomaError(0, f"релиз {number} не собрался за {timeout_s:.0f} с")
            if on_poll:
                on_poll(info)
            time.sleep(poll_s)

    # окружения
    def environments(self, app: str) -> List[dict]:
        return self._get(app, "environments")["data"]

    def promote(self, app: str, release: Optional[int] = None) -> dict:
        return self._post(app, "promote", payload={"release": release} if release else {})

    def rollback(self, app: str, environment: str = "prod") -> dict:
        return self._post(app, "rollback", payload={"environment": environment})

    def deploy_to(self, app: str, environment: str, release: Optional[int]) -> dict:
        return self._post(app, "environments", environment, payload={"release": release})

    def stop(self, app: str, environment: Optional[str] = None) -> dict:
        return self._post(app, "stop", payload={"environment": environment} if environment else {})

    # процессы
    def processes(self, app: str, environment: Optional[str] = None) -> List[dict]:
        query = f"environment={_q(environment)}" if environment else ""
        return self._get(app, "processes", query=query)["data"]

    def logs(self, app: str, process: str, *, environment: str = "prod", instance: int = 0,
             tail: int = 200) -> str:
        url = (self._url(app, "processes", process, "logs")
               + f"?environment={_q(environment)}&instance={instance}&tail={tail}")
        _s, _h, body = request("GET", url, key=self.looma.key)
        return body.decode(errors="replace")

    def restart(self, app: str, process: str, environment: str = "prod") -> List[dict]:
        url = self._url(app, "processes", process, "restart") + f"?environment={_q(environment)}"
        return send_json("POST", url, {}, key=self.looma.key)["data"]

    # секреты и данные
    def secrets(self, app: str) -> List[dict]:
        return self._get(app, "secrets")["data"]

    def set_secrets(self, app: str, values: dict) -> List[dict]:
        return send_json("PUT", self._url(app, "secrets"), values, key=self.looma.key)["data"]

    def data(self, app: str) -> List[dict]:
        return self._get(app, "data")["data"]

    def rotate_token(self, app: str) -> dict:
        return self._post(app, "token", "rotate")

    def check_manifest(self, text: str) -> dict:
        """Проверить `looma.yaml` без релиза: ошибки и предупреждения о моделях."""
        return send_json("POST", self.looma.url("/v1/manifests/check"), {"manifest": text},
                         key=self.looma.key)

    def stats(self, app: str, days: int = 30) -> dict:
        """Статистика автора: запросы по каналам, клиенты, события, модели, себестоимость."""
        return self._get(app, "stats", query=f"days={int(days)}")

    # маркетплейс
    def publish(self, app: str) -> dict:
        """Карточка из релиза на prod — на модерацию."""
        return self._post(app, "listing")

    def listing(self, app: str) -> dict:
        return self._get(app, "listing")

    def unpublish(self, app: str) -> dict:
        _s, _h, body = request("DELETE", self._url(app, "listing"), key=self.looma.key)
        return json.loads(body) if body else {}

    # looma dev
    def dev(self, app: str, manifest: str) -> dict:
        """Dev-токен для своей машины: модели и манифест — из присланного looma.yaml."""
        return self._post(app, "dev", payload={"manifest": manifest})

    def dev_quota(self, app: str) -> dict:
        return self._get(app, "dev")

    def dev_revoke(self, app: str) -> dict:
        _s, _h, body = request("DELETE", self._url(app, "dev"), key=self.looma.key)
        return json.loads(body) if body else {}


class Entries:
    """Свои модели автора в каталоге — то, на чём стоят `looma model` и MCP.

    Модель бывает: свои веса на движке площадки или движке автора (`repo`,
    `weights`), модель каталога с адаптером LoRA (`base` и `adapter`). Системный
    промпт и свой вход поверх модели, а также граф ComfyUI — рецепт (`Recipes`):
    граф на наборах вне общей сборки или на своих узлах закрепляет сборку."""

    def __init__(self, looma: Looma) -> None:
        self.looma = looma

    def _url(self, *parts) -> str:
        return self.looma.url("/api/services" + "".join(f"/{_q(str(p))}" for p in parts))

    def _send(self, method: str, url: str, payload=None) -> dict:
        return send_json(method, url, payload, key=self.looma.key)

    def mine(self) -> dict:
        """`{"services": […], "handle": имя автора}`."""
        return get_json(self._url(), key=self.looma.key)

    def list(self) -> List[dict]:
        return self.mine()["services"]

    def find(self, name: str) -> Optional[dict]:
        """Модель по полному имени (адрес весов или `автор/имя`), по имени без автора или по номеру."""
        doc = self.mine()
        wanted = {name, f"{doc.get('handle') or ''}/{name}"}
        return next((e for e in doc["services"]
                     if e["label"] in wanted or str(e["id"]) == str(name)), None)

    def create(self, payload: dict) -> dict:
        return self._send("POST", self._url(), payload)

    def update(self, entry_id, payload: dict) -> dict:
        """Цена (`price`, копейки), описание (`summary`), пределы реплик
        (`min_replicas`, `max_replicas`)."""
        return self._send("PATCH", self._url(entry_id), payload)

    def publish(self, entry_id) -> dict:
        """Подать на публикацию: после проверки площадки запись зовут все."""
        return self._send("POST", self._url(entry_id, "publish"))

    def unpublish(self, entry_id) -> dict:
        return self._send("POST", self._url(entry_id, "unpublish"))

    def delete(self, entry_id) -> dict:
        _s, _h, body = request("DELETE", self._url(entry_id), key=self.looma.key)
        return json.loads(body) if body else {}

    def logs(self, entry_id, tail: int = 200) -> dict:
        """Хвост лога реплик своей модели: почему движок не встал или падает."""
        return get_json(self._url(entry_id, "logs") + f"?tail={int(tail)}", key=self.looma.key)

    def check(self, payload: dict) -> dict:
        """Проверить веса без запуска: формат, размер, встанет ли модель в сети."""
        return self._send("POST", self.looma.url("/api/models/check"), payload)

    def engines(self) -> dict:
        """Движки площадки и поля их рецептов."""
        return get_json(self.looma.url("/api/engines"), key=self.looma.key)

    def set_handle(self, handle: str) -> dict:
        """Имя автора: с него начинаются имена его моделей. Задаётся один раз."""
        return self._send("PATCH", self.looma.url("/api/me"), {"handle": handle})

    def adapters(self) -> List[dict]:
        """Адаптеры LoRA проекта: из обучения и загруженные."""
        return get_json(self.looma.url("/v1/adapters"), key=self.looma.key)["data"]


class Weights:
    """Записи весов каталога — то, на чём стоят `looma weights` и MCP
    `looma_weights`.

    Запись — репозиторий HuggingFace целиком или отдельные файлы, закреплённые
    коммитом: каждая версия записи держит свой коммит. Из записи собирается
    своя модель (`looma model add --weights автор/веса`), паспорт модели
    показывает, чьи в ней веса. Сначала запись видит только автор; открытую
    другие авторы выбирают для своих моделей."""

    def __init__(self, looma: Looma) -> None:
        self.looma = looma

    def _url(self, ref: str = "") -> str:
        tail = f"/{urllib.parse.quote(ref.strip('/'), safe='/')}" if ref else ""
        return self.looma.url(f"/api/weights{tail}")

    def view(self) -> dict:
        """`{"mine": […], "open": […], "adapters": […], "limit", "max_gib", "handle"}`:
        свои записи, открытые записи других авторов, свои адаптеры LoRA."""
        return get_json(self._url(), key=self.looma.key) or {}

    def choices(self) -> List[dict]:
        """Записи для своей модели: свои и открытые, репозиторий целиком."""
        return (get_json(self._url("choices"), key=self.looma.key) or {}).get("weights") or []

    def add(self, source: str = "", *, repo: str = "", files: Optional[list] = None,
            name: str = "", summary: str = "", revision: str = "", folder: str = "",
            public: bool = False) -> dict:
        """Завести запись или закрепить свою заново (новая версия, если коммит
        другой). `source` — `владелец/репозиторий` целиком или
        `владелец/репозиторий/путь/файл.safetensors`; `folder` — папка файла в
        раскладке ComfyUI. Площадка проверит веса по правилам своих моделей и
        закрепит коммит по HuggingFace."""
        body: dict = {}
        if source:
            body["ref"] = source
        if repo:
            body["repo"] = repo
        if files:
            body["files"] = files
        for key, value in (("name", name), ("summary", summary), ("revision", revision),
                           ("folder", folder)):
            if value:
                body[key] = value
        if public:
            body["open"] = True
        return send_json("POST", self._url(), body, key=self.looma.key, timeout=120)

    def get(self, ref: str) -> dict:
        """Запись с версиями: своя или открытая."""
        return get_json(self._url(ref), key=self.looma.key)

    def update(self, ref: str, payload: dict) -> dict:
        """`{"open": true|false}` — открыть другим авторам или закрыть;
        `{"summary": …}` — описание."""
        return send_json("PATCH", self._url(ref), payload, key=self.looma.key)

    def remove(self, ref: str) -> dict:
        """Убрать запись. Модели на ней продолжают работать."""
        return send_json("DELETE", self._url(ref), key=self.looma.key)


class Recipes:
    """Записи рецептов каталога — то, на чём стоят `looma recipe` и MCP
    `looma_recipe`.

    Рецепт — задача поверх модели: настройка (`base`, `preset`), поля движка
    автора (`engine`, `fields`) или граф ComfyUI (`graph`; его же сохраняет
    редактор ComfyUI). Каждая правка даёт новую версию.

    Рецепт-настройку зовут по имени, как модель (`Looma.chat(...,
    model="автор/рецепт")`): своих реплик у него нет. У него надбавка к цене
    модели (`update(price=…)`) и публикация (`publish`: после проверки
    площадки его зовут все, содержимое скрыто). Граф ComfyUI с описанием
    вызова (выход и входы) зовут по имени так же (`Looma.image`, `Looma.video`
    или свой API `Looma.run("автор/граф", …)`): считают общие реплики ComfyUI
    площадки, цена за вызов (`update(price={"price_call": копейки})`), время
    карты автору в расходы. Открыть рецепт авторам (`open`) — другое: его видят
    целиком и копируют. Рецепт полей публикуют моделью (`create_model`).

    Каждая версия — черновик: автор зовёт её как `автор/рецепт@N`, свежую —
    `автор/рецепт@черновик`. Черновик настройки зовут как модель
    (`Looma.chat("anna/tone@2", …)`), черновик полей движка или графа —
    заданием (`call`)."""

    def __init__(self, looma: Looma) -> None:
        self.looma = looma

    def _url(self, ref: str = "", tail: str = "") -> str:
        path = f"/{urllib.parse.quote(ref.strip('/'), safe='/')}" if ref else ""
        return self.looma.url(f"/api/recipes{path}{tail}")

    def view(self) -> dict:
        """`{"mine": […], "open": […], "handle"}`: свои рецепты и открытые других авторов."""
        return get_json(self._url(), key=self.looma.key) or {}

    def get(self, ref: str) -> dict:
        return get_json(self._url(ref), key=self.looma.key)

    def add(self, name: str, *, base: str = "", preset: Optional[dict] = None,
            engine: str = "", fields: Optional[dict] = None, summary: str = "",
            graph: Optional[dict] = None, description: str = "",
            price: Optional[dict] = None, build: str = "", own: bool = False,
            trial: bool = False) -> dict:
        """Завести рецепт или новую версию своего: настройка (`base`, `preset`,
        по желанию надбавка `price` в копейках и закреплённая сборка модели
        `build`), поля движка автора (`engine`, `fields`) или граф ComfyUI
        (`graph` в API-формате и по желанию `description`, текст описания
        `*.comfy.yaml`; `build` — сборка ComfyUI с наборами узлов вне общей
        сборки, `own` — считать на своих узлах автора). `trial` — проба: версию
        зовут черновиком, по имени рецепт отвечает последней сохранённой."""
        body: dict = {"name": name}
        if trial:
            body["trial"] = True
        if base:
            body.update(kind="preset", base=base, preset=preset or {})
            if build:
                body["build"] = build
        if engine:
            body.update(kind="fields", engine=engine, fields=fields or {})
        if graph is not None:
            body.update(kind="graph", graph=graph)
            if description:
                body["description"] = description
            if build:
                body["build"] = build
            if own:
                body["own"] = True
        if summary:
            body["summary"] = summary
        if price is not None:
            body["price"] = price
        return send_json("POST", self._url(), body, key=self.looma.key)

    def update(self, ref: str, *, summary: Optional[str] = None,
               price: Optional[dict] = None) -> dict:
        """Описание и надбавка рецепта-настройки к цене модели (копейки в единицах
        её рода; `{}` — без надбавки)."""
        body: dict = {}
        if summary is not None:
            body["summary"] = summary
        if price is not None:
            body["price"] = price
        return send_json("PATCH", self._url(ref), body, key=self.looma.key)

    def graph(self, ref: str, *, editor: bool = False) -> dict:
        """Граф рецепта ComfyUI: `{ref, version, graph, output?, inputs?, weights?}`;
        `ref` может нести версию (`автор/рецепт@2`). `editor` — формат редактора."""
        name, _, version = ref.partition("@")
        query = "&".join(x for x in (f"version={version}" if version else "",
                                     "format=editor" if editor else "") if x)
        return get_json(self._url(name, "/graph") + (f"?{query}" if query else ""),
                        key=self.looma.key)

    def copy(self, ref: str, name: str = "") -> dict:
        """Копия открытого рецепта у себя, с пометкой «основано на …»."""
        return send_json("POST", self._url(ref, "/copy"), {"name": name} if name else {},
                         key=self.looma.key)

    def publish(self, ref: str) -> dict:
        """Опубликовать рецепт-настройку: после проверки площадки его зовут все по
        его цене. У опубликованного на проверку уходит свежая версия, а отвечает
        прежняя до одобрения."""
        return send_json("POST", self._url(ref, "/publish"), {}, key=self.looma.key)

    def unpublish(self, ref: str) -> dict:
        """Снять с публикации: снова зовёт только автор."""
        return send_json("POST", self._url(ref, "/unpublish"), {}, key=self.looma.key)

    def open(self, ref: str) -> dict:
        """Открыть рецепт другим авторам: свежая версия идёт на проверку площадки,
        после неё рецепт видят целиком и копируют."""
        return send_json("POST", self._url(ref, "/open"), {}, key=self.looma.key)

    def close(self, ref: str) -> dict:
        """Закрыть рецепт для авторов: содержимое снова видит только автор."""
        return send_json("POST", self._url(ref, "/close"), {}, key=self.looma.key)

    def remove(self, ref: str, *, force: bool = False) -> dict:
        """Убрать рецепт. По имени он больше не отвечает; модели из рецептов
        полей работают дальше. Опубликованный — только с `force`: его зовут
        клиенты."""
        return send_json("DELETE", self._url(ref) + ("?force=true" if force else ""),
                         key=self.looma.key)

    def call(self, model: str, *, inputs: Optional[dict] = None,
             files: Optional[Dict[str, str]] = None, wait: bool = True, poll_s: float = 2.0,
             timeout_s: float = 3600.0) -> "Job":
        """Вызов черновика рецепта полей движка автора или графа ComfyUI заданием
        (`POST /v1/jobs`, `type: recipe`): `model` — `автор/рецепт@N` или
        `автор/рецепт@черновик`; `inputs` — входы по именам (у графа пусто:
        значения в самом графе); `files` — имя → номер файла из `Looma.upload`.
        Считают общие реплики движка; ответ — `Job`: `.content()`, `.outputs`,
        `.save_outputs()`, `.cancel()`. Время карты платит тот, кто зовёт."""
        body = {"type": "recipe", "input": {"model": model, "inputs": inputs or {},
                                            **({"files": files} if files else {})}}
        job = Job(self.looma, send_json("POST", self.looma.url("/v1/jobs"), body,
                                        key=self.looma.key, timeout=120))
        return job.wait(poll_s=poll_s, timeout_s=timeout_s) if wait else job

    def create_model(self, ref: str, name: str, **more) -> dict:
        """Своя модель из своего рецепта полей: `POST /api/services` с `recipe`.
        Настройку и граф ComfyUI моделью не делают: их зовут по имени."""
        return send_json("POST", self.looma.url("/api/services"),
                         {"recipe": ref, "name": name, **more}, key=self.looma.key)


class Builds:
    """Сборки: движок конкретной версии с набором расширений, у неё автор,
    описание и карты, на которых она работает.

    Модель это веса и сборка; у одной модели может быть несколько сборок
    (FreeToken на V100, vLLM на 4090 и A30). Обычный вызов идёт на реплику
    любой из них, площадка выбирает сама. Закрепить сборку (`build=` в вызове,
    `build:` в шаге `gpu:` манифеста, `build` у рецепта) нужно, только когда
    сервису важно поведение именно этой сборки: тогда отвечает только она, а
    закрепление может стоить надбавку её автора.

    Сборки площадки: её движки (`looma/vllm`, `looma/torch`…). Движок автора
    после ревью тоже сборка (`автор/движок`). Свою сборку из движка и открытых
    расширений заводят `add`."""

    def __init__(self, looma: Looma) -> None:
        self.looma = looma

    def _url(self, tail: str = "") -> str:
        return self.looma.url(f"/api/builds{tail}")

    def list(self) -> List[dict]:
        """Сборки, которые можно назвать: `{ref, kind, summary, cards, author,
        engine, engine_version, extensions, surcharge, models}`."""
        return (get_json(self._url(), key=self.looma.key) or {}).get("builds") or []

    def get(self, ref: str) -> dict:
        return get_json(self._url("/" + urllib.parse.quote(ref.strip("/"), safe="/")),
                        key=self.looma.key)

    def add(self, name: str, *, engine: str, extensions: Iterable[str], summary: str = "",
            cards: str = "", surcharge: Optional[dict] = None) -> dict:
        """Своя сборка `автор/имя`: движок (`looma/comfyui`, `автор/движок`) и
        открытые расширения к нему (`автор/набор[@N]`). Надбавка `surcharge` в
        копейках по единицам цены берётся, когда сборку закрепляют."""
        body: dict = {"name": name, "engine": engine, "extensions": list(extensions),
                      "summary": summary, "cards": cards}
        if surcharge is not None:
            body["surcharge"] = surcharge
        return send_json("POST", self._url(), body, key=self.looma.key)

    def update(self, ref: str, *, summary: Optional[str] = None, cards: Optional[str] = None,
               surcharge: Optional[dict] = None) -> dict:
        """Описание, карты и надбавка своей сборки или своего движка."""
        body = {k: v for k, v in (("summary", summary), ("cards", cards),
                                  ("surcharge", surcharge)) if v is not None}
        return send_json("PATCH", self._url("/" + urllib.parse.quote(ref.strip("/"), safe="/")),
                         body, key=self.looma.key)

    def attach(self, model: str, build: str, *, own: bool = False, name: str = "") -> dict:
        """Присоединить сборку, прошедшую ревью, к модели: обычные вызовы модели
        пойдут и на её реплики. `own=True` — своя сборка на своих узлах: она
        отвечает только вам и вашим сервисам и зовётся `автор/name`."""
        body: dict = {"model": model, "build": build}
        if own:
            body.update(own=True, name=name)
        return send_json("POST", self._url("/attach"), body, key=self.looma.key)

    def detach(self, row_id: Optional[int] = None, *, model: str = "", build: str = "") -> dict:
        """Отцепить сборку от модели: номер строки сборки (`id` из `attach`
        или `builds` модели) или имя модели и сборки (так отцепляет тот, кто
        присоединил сборку к модели площадки)."""
        body = {"id": int(row_id)} if row_id is not None else {"model": model, "build": build}
        return send_json("POST", self._url("/detach"), body, key=self.looma.key)


class Access:
    """Доступы сервисов к каталогу человека: кому он разрешил действовать.
    То, на чём стоят `looma access` и MCP `looma_access`. Разрешают на странице
    витрины, а смотрят и отзывают и ключом самого человека."""

    def __init__(self, looma: Looma) -> None:
        self.looma = looma

    def list(self) -> List[dict]:
        return (get_json(self.looma.url("/api/market/consents"), key=self.looma.key)
                or {}).get("data") or []

    def revoke(self, consent_id: int) -> dict:
        """Отозвать: действует на следующем запросе сервиса."""
        return send_json("DELETE", self.looma.url(f"/api/market/consents/{int(consent_id)}"),
                         key=self.looma.key)


class Comfy:
    """Граф ComfyUI: разбор, наборы узлов, файлы весов, редактор. Сам граф —
    рецепт (`Recipes.add(graph=…, description=…)`) на модели ComfyUI площадки."""

    def __init__(self, looma: Looma) -> None:
        self.looma = looma

    def inspect(self, graph: dict) -> dict:
        """Разбор графа без запуска: узлы ядра, узлы наборов площадки и узлы,
        которых нет нигде; выход, файлы весов, поля, похожие на входы,
        черновик описания вызова (с `extensions`, если граф пользуется
        наборами)."""
        return send_json("POST", self.looma.url("/api/comfyui/inspect"), {"graph": graph},
                         key=self.looma.key)

    def extensions(self) -> list:
        """Наборы узлов, которые можно назвать в модели: одобренные расширения
        движка `looma/comfyui` (свои и открытые) с узлами, загрузчиками и
        папками весов."""
        return (get_json(self.looma.url("/api/comfyui/extensions"), key=self.looma.key)
                or {}).get("extensions") or []

    # ------------------------------------- граф без модели (прежние команды)
    def run(self, graph: dict, *, weights: Optional[list] = None, description: str = "",
            files: Optional[Dict[str, str]] = None) -> dict:
        """Позвать граф на общей реплике ComfyUI (прежняя команда). Веса —
        списком `{folder, repo, file}` или из описания графа (`description`,
        текст `*.comfy.yaml`); `files` — входные файлы по именам, которые граф
        грузит (base64). Ответ — вызов в очереди: `wait_run` дождётся."""
        body: dict = {"graph": graph, "files": files or {}}
        if weights is not None:
            body["weights"] = weights
        if description:
            body["description"] = description
        return send_json("POST", self.looma.url("/api/comfyui/runs"), body, key=self.looma.key,
                         timeout=120)

    def runs(self, limit: int = 20) -> list:
        return (get_json(self.looma.url(f"/api/comfyui/runs?limit={int(limit)}"),
                         key=self.looma.key) or {}).get("runs") or []

    def run_status(self, run_id: str) -> dict:
        return get_json(self.looma.url(f"/api/comfyui/runs/{_q(run_id)}"), key=self.looma.key)

    def cancel_run(self, run_id: str) -> dict:
        return send_json("POST", self.looma.url(f"/api/comfyui/runs/{_q(run_id)}/cancel"),
                         key=self.looma.key)

    # ----------------------------------------------- редактор
    def editor(self) -> dict:
        """Адрес редактора ComfyUI площадки: `{url}`. Его открывают в браузере;
        вход — учётной записью витрины и согласием редактору (общий механизм
        прав сервисов)."""
        return send_json("POST", self.looma.url("/api/comfyui/editor"), {}, key=self.looma.key)

    # ----------------------------------------------- файлы графов
    def weights(self) -> dict:
        """Файлы графов ComfyUI: файлы своих записей весов с папкой ComfyUI
        (`mine`) и общий список (`platform`: записи площадки `looma/…`,
        открытые записи авторов, веса опубликованных графов). Вызов без списка
        весов берёт файлы загрузчиков отсюда. Записи целиком: `Looma.weights`."""
        return get_json(self.looma.url("/api/comfyui/weights"), key=self.looma.key) or {}

    def add_weight(self, ref: str, folder: str, *, revision: str = "") -> dict:
        """Файл `владелец/репозиторий/путь` с папкой ComfyUI (`folder`) своей
        записью весов: площадка проверит его по правилам весов и закрепит коммитом.
        Уже заведённый закрепит заново (без `revision` на последний коммит). Ответ
        называет запись (`entry`)."""
        body = {"ref": ref, "folder": folder, **({"revision": revision} if revision else {})}
        return send_json("POST", self.looma.url("/api/comfyui/weights"), body,
                         key=self.looma.key, timeout=120)

    def remove_weight(self, ref) -> dict:
        """Закрыть свою запись с этим файлом: `автор/веса`, `владелец/репозиторий/путь`
        или имя файла."""
        path = urllib.parse.quote(str(ref), safe="/")
        return send_json("DELETE", self.looma.url(f"/api/comfyui/weights/{path}"),
                         key=self.looma.key)

    def run_graph(self, run_id: str) -> dict:
        """Граф вызова, как его прислали (из редактора, kit, API): из него
        делают рецепт — `looma comfy inspect cmp_… --write имя.comfy.yaml`, потом
        `looma recipe add имя --from имя.comfy.yaml`."""
        return get_json(self.looma.url(f"/api/comfyui/runs/{_q(run_id)}/graph"), key=self.looma.key)

    def output(self, run_id: str, index: int) -> bytes:
        """Файл вызова по номеру (`outputs[].index`)."""
        return self.looma.download(f"/api/comfyui/runs/{_q(run_id)}/outputs/{int(index)}")

    def wait_run(self, run_id: str, *, on_change: Optional[Callable[[dict], None]] = None,
                 poll_s: float = 2.0, timeout_s: float = 3600.0) -> dict:
        """Ждать конца вызова; `on_change` слышит каждое новое состояние."""
        deadline = time.monotonic() + timeout_s
        last = None
        while True:
            doc = self.run_status(run_id)
            seen = (doc.get("status"), doc.get("stage"), json.dumps(doc.get("at")),
                    doc.get("phase"))
            if seen != last and on_change is not None:
                on_change(doc)
            last = seen
            if doc.get("status") in ("completed", "failed", "cancelled"):
                return doc
            if time.monotonic() > deadline:
                return doc
            time.sleep(poll_s)


class Engines:
    """Свои движки и расширения автора — то, на чём стоит `looma engine`.

    Движок публикуют папкой из рабочей среды, как сервис (`submit_archive`):
    папка с `looma-engine.yaml` упаковывается и уходит на ревью площадки. По
    желанию вместо папки называют открытый репозиторий на GitHub и коммит
    (`submit`). После одобрения на движке собирают модели (`looma model add
    --engine автор/движок`). На свои узлы без ревью — `try_archive`."""

    def __init__(self, looma: Looma) -> None:
        self.looma = looma

    def _url(self, *parts) -> str:
        return self.looma.url("/api/layers" + "".join(f"/{_q(str(p))}" for p in parts))

    def mine(self) -> dict:
        """`{"layers": […], "handle": имя автора}`."""
        return get_json(self._url(), key=self.looma.key)

    def list(self) -> List[dict]:
        return self.mine()["layers"]

    def submit(self, *, repo: str, commit: str, path: str = "", kind: str = "engine",
               fee: Optional[dict] = None, own: bool = False) -> dict:
        """Подать версию на ревью из репозитория на GitHub (необязательный путь;
        основной — `submit_archive`). То же содержимое второй раз — прежняя версия.
        `fee` — доля автора движка с чужих вызовов, копейки за 1M токенов
        (`price_in`, `price_out`); закрепляется за версией. `own=True` — версия
        без ревью для своих узлов: одобрена сразу, работает только у автора."""
        payload = {"repo": repo, "commit": commit, "kind": kind}
        if path:
            payload["path"] = path
        if fee:
            payload["fee"] = fee
        if own:
            payload["own"] = True
        return send_json("POST", self._url(), payload, key=self.looma.key)

    def submit_archive(self, archive: bytes, *, kind: str = "engine",
                       fee: Optional[dict] = None, origin: str = "") -> dict:
        """Подать версию на ревью папкой движка: архив (tar.gz, как его делает
        `ops.pack_engine`) прямо из рабочей среды, без GitHub. `origin` —
        необязательная ссылка на код (репозиторий, страница); площадка её не
        проверяет, только показывает рядом с версией."""
        payload = {"kind": kind, "archive": base64.b64encode(archive).decode()}
        if fee:
            payload["fee"] = fee
        if origin:
            payload["origin"] = origin
        return send_json("POST", self._url(), payload, key=self.looma.key, timeout=300.0)

    def code(self, ref: str, *, number: Optional[int] = None) -> dict:
        """Код одобренной версии движка автора: источник, команда, зависимости,
        файлы. Его читает любой, кто вошёл: например, владелец узла, решающий,
        какие движки принимать. Без номера — последняя одобренная версия."""
        author, _, name = ref.partition("/")
        query = f"?version={int(number)}" if number else ""
        return get_json(self._url(author, name, "code") + query, key=self.looma.key)

    def code_file(self, ref: str, path: str, *, number: Optional[int] = None) -> dict:
        """Один файл одобренной версии, текстом."""
        author, _, name = ref.partition("/")
        query = {"path": path, **({"version": str(int(number))} if number else {})}
        return get_json(self._url(author, name, "code", "file") + "?"
                        + urllib.parse.urlencode(query),
                        key=self.looma.key)

    def try_archive(self, archive: bytes, *, kind: str = "engine") -> dict:
        """Версия для своих узлов из архива папки движка (tar.gz): без
        GitHub и без ревью. Работает только на узлах автора."""
        payload = {"own": True, "kind": kind,
                   "archive": base64.b64encode(archive).decode()}
        return send_json("POST", self._url(), payload, key=self.looma.key, timeout=300.0)

    def share(self, ref: str, public: bool) -> dict:
        """Открыть движок или расширение другим авторам или закрыть. `ref` —
        `автор/движок`."""
        author, _, name = ref.partition("/")
        return send_json("PATCH", self._url(author, name), {"public": bool(public)},
                         key=self.looma.key)


class Nodes:
    """Свои узлы автора: машины с видеокартой, подключённые к площадке.

    Ключом для выкатки (`looma login`) узел подключают «только для себя»,
    переименовывают и отключают. Делиться узлом с сетью и выбирать, чей код он
    принимает, решает владелец в кабинете автора."""

    def __init__(self, looma: Looma) -> None:
        self.looma = looma

    def _url(self, *parts) -> str:
        return self.looma.url("/api/nodes" + "".join(f"/{_q(str(p))}" for p in parts))

    def mine(self) -> dict:
        """`{"nodes": […], "keys": […]}`: узлы с состоянием, работой, движками,
        которые на них встанут, и начисленным."""
        return get_json(self._url(), key=self.looma.key)

    def list(self) -> List[dict]:
        return self.mine()["nodes"]

    def find(self, name: str) -> Optional[dict]:
        """Узел по имени или подписи."""
        return next((n for n in self.list() if name in (n["node_id"], n.get("title"))), None)

    def connect(self, label: str = "") -> dict:
        """Ключ и команда подключения новой машины. Ключ показывается один
        раз: команду запускают на машине с видеокартой."""
        return send_json("POST", self._url("keys"), {"label": label}, key=self.looma.key)

    def rename(self, node_id: str, title: str) -> dict:
        return send_json("PATCH", self._url(node_id), {"title": title}, key=self.looma.key)

    def disconnect(self, key_id: str) -> dict:
        """Отозвать ключ узла: машина отключается, работа на ней снимается."""
        _s, _h, body = request("DELETE", self._url("keys", key_id), key=self.looma.key)
        return json.loads(body) if body else {}

    def forget(self, node_id: str) -> dict:
        """Убрать из списка узел, которого нет на связи."""
        _s, _h, body = request("DELETE", self._url(node_id), key=self.looma.key)
        return json.loads(body) if body else {}


__all__ = ["Answer", "Apps", "Builds", "Engines", "Entries", "Job", "Looma", "Nodes", "Recipes",
           "Video", "Weights", "client_of"]
