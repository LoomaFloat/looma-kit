"""Образцы движков на языках площадки и с JSON-файлом релиза: договор HTTP
без видеокарты, весов и ffmpeg."""

from __future__ import annotations

import base64
import importlib.util
import json
import struct
import sys
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

ENGINES = Path(__file__).resolve().parent.parent / "engines"


def _serve(name: str, folder: str, package: str, monkeypatch, options: dict = None):
    monkeypatch.setenv("LOOMA_ENGINE_OPTIONS", json.dumps(options or {}))
    monkeypatch.setenv("LOOMA_MODEL_ID", f"anna/{folder}")
    spec = importlib.util.spec_from_file_location(
        f"{package}_under_test", ENGINES / folder / package / "server.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), module.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    module.base = f"http://127.0.0.1:{httpd.server_address[1]}"
    module.httpd = httpd
    return module


@pytest.fixture
def served(monkeypatch):
    started = []

    def start(folder, package, options=None):
        module = _serve(folder, folder, package, monkeypatch, options)
        started.append(module)
        return module

    yield start
    for module in started:
        module.httpd.shutdown()
        sys.modules.pop(f"{module.__name__}", None)


def _call(module, method, path, body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(module.base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json",
                                              **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=20) as answer:
            return answer.status, dict(answer.headers), answer.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


def _manifest(folder: str) -> str:
    return (ENGINES / folder / "looma-engine.yaml").read_text()


# ------------------------------------------------------------- изображения
def test_cpu_image_answers_the_image_language(served):
    assert "kinds: [image]" in _manifest("cpu-image")
    engine = served("cpu-image", "cpu_image", {"time": "night"})
    assert _call(engine, "GET", "/health")[0] == 200
    status, _head, body = _call(engine, "POST", "/v1/images/generations",
                                {"model": "anna/sketch", "prompt": "маяк", "n": 2,
                                 "size": "256x256", "response_format": "b64_json"})
    assert status == 200
    data = json.loads(body)["data"]
    # Счёт площадки идёт по числу элементов data; изображения всегда b64_json.
    assert len(data) == 2
    first = base64.b64decode(data[0]["b64_json"])
    assert first.startswith(b"\x89PNG") and struct.unpack(">II", first[16:24]) == (256, 256)
    assert data[0]["b64_json"] != data[1]["b64_json"]
    # Тот же промпт и seed дают то же изображение.
    again = json.loads(_call(engine, "POST", "/v1/images/generations",
                             {"prompt": "маяк", "size": "256x256"})[2])["data"][0]
    assert again["b64_json"] == data[0]["b64_json"]
    # Отказы словами; правок изображений движок не делает: 404 по договору.
    assert _call(engine, "POST", "/v1/images/generations", {"prompt": ""})[0] == 400
    status, _head, body = _call(engine, "POST", "/v1/images/generations",
                                {"prompt": "x", "size": "300x300"})
    assert status == 400 and "size" in json.loads(body)["error"]["message"]
    assert _call(engine, "POST", "/v1/images/generations", {"prompt": "x", "n": 9})[0] == 400
    assert _call(engine, "POST", "/v1/images/edits", {"prompt": "x"})[0] == 404
    # Свой API есть у любого движка.
    status, _head, body = _call(engine, "GET", "/palette?prompt=%D0%BC%D0%B0%D1%8F%D0%BA")
    assert status == 200 and set(json.loads(body)) == {"sky_top", "sky_low", "sun", "hills"}


# ------------------------------------------------------- эмбеддинги и rerank
@pytest.fixture
def embedder(served):
    engine = served("mini-embed", "mini_embed", {"query_prefix": "q: ", "document_prefix": "d: "})
    seen = []

    def encode(texts):
        """Подмена кодировщика: вектор по первой букве, токены по словам."""
        seen.append(list(texts))
        vectors = []
        for text in texts:
            body = text.split(": ", 1)[-1]
            vectors.append([1.0, 0.0] if body[:1] in "аa" else [0.6, 0.8])
        return vectors, sum(len(t.split()) for t in texts)

    engine.encode = encode
    engine.seen = seen
    return engine


def test_mini_embed_waits_for_the_model(embedder):
    assert "kinds: [embedding, rerank]" in _manifest("mini-embed")
    status, _head, body = _call(embedder, "GET", "/health")
    assert status == 503 and json.loads(body)["status"] == "loading"
    assert _call(embedder, "POST", "/v1/embeddings", {"input": "a"})[0] == 503


def test_mini_embed_answers_embeddings_and_rerank(embedder):
    embedder.STATE["ready"] = True
    status, _head, body = _call(embedder, "POST", "/v1/embeddings",
                                {"model": "anna/mini", "input": ["альфа", "бета гамма"]})
    doc = json.loads(body)
    assert status == 200 and [d["index"] for d in doc["data"]] == [0, 1]
    assert doc["data"][0]["embedding"] == [1.0, 0.0]
    # Токены в usage: по ним площадка считает вызов.
    assert doc["usage"] == {"prompt_tokens": 5, "total_tokens": 5}
    # Без input_type текст документ; запрос со своей приставкой.
    assert embedder.seen[-1] == ["d: альфа", "d: бета гамма"]
    _call(embedder, "POST", "/v1/embeddings", {"input": "альфа", "input_type": "query"})
    assert embedder.seen[-1] == ["q: альфа"]
    # base64 шлют SDK OpenAI и kit: float32 по порядку байтов little-endian.
    doc = json.loads(_call(embedder, "POST", "/v1/embeddings",
                           {"input": "бета", "encoding_format": "base64",
                            "dimensions": 1})[2])
    raw = base64.b64decode(doc["data"][0]["embedding"])
    assert struct.unpack("<1f", raw) == (1.0,)
    assert _call(embedder, "POST", "/v1/embeddings", {"input": [1, 2]})[0] == 400
    assert _call(embedder, "POST", "/v1/embeddings",
                 {"input": "x", "encoding_format": "int8"})[0] == 400

    status, _head, body = _call(embedder, "POST", "/v1/rerank",
                                {"query": "альфа", "top_n": 2, "return_documents": True,
                                 "documents": ["бета", {"text": "альфа"}, "вега"]})
    doc = json.loads(body)
    assert status == 200 and [r["index"] for r in doc["results"]] == [1, 0]
    assert doc["results"][0]["relevance_score"] == 1.0
    assert doc["results"][0]["document"] == {"text": "альфа"}
    assert embedder.seen[-1][0] == "q: альфа" and embedder.seen[-1][1] == "d: бета"
    assert doc["usage"]["prompt_tokens"] == 8
    assert _call(embedder, "POST", "/v1/rerank", {"query": "", "documents": ["a"]})[0] == 400
    assert _call(embedder, "POST", "/v1/rerank", {"query": "a", "documents": []})[0] == 400


# ------------------------------------------------------------------ видео
def test_frames_video_answers_with_a_file(served, tmp_path):
    assert "kinds: [video]" in _manifest("frames-video")
    engine = served("frames-video", "frames_video", {"fps": 10})
    health = json.loads(_call(engine, "GET", "/health")[2])
    assert health["capabilities"] == {"video": {"tasks": ["frames"], "inputs": [],
                                               "limits": {"seconds": 10}}}
    for unsupported in ({"task": "edit"}, {"conditions": [{"type": "image"}]}):
        assert _call(engine, "POST", "/v1/videos", {"prompt": "x", **unsupported})[0] == 400
    got = {}

    def encode(path, width, height, pictures):
        """Подмена ffmpeg: считаем кадры и проверяем их размер."""
        pictures = list(pictures)
        got.update(width=width, height=height, count=len(pictures),
                   sizes={len(p) for p in pictures})
        Path(path).write_bytes(b"\x00\x00\x00\x08ftyp")

    engine.encode = encode
    status, head, body = _call(engine, "POST", "/v1/videos",
                               {"model": "anna/frames", "prompt": "волна", "seconds": 3,
                                "size": "320x180"})
    assert status == 200 and head["Content-Type"] == "video/mp4"
    assert body == b"\x00\x00\x00\x08ftyp"
    assert got == {"width": 320, "height": 180, "count": 30, "sizes": {320 * 180 * 3}}
    # Секунды ролика движок называет сам: по ним площадка считает вызов.
    assert head["X-Looma-Units"] == "3.000"
    assert _call(engine, "POST", "/v1/videos", {"prompt": "x", "seconds": 60})[0] == 400
    assert _call(engine, "POST", "/v1/videos", {"prompt": "x", "size": "321x180"})[0] == 400
    assert _call(engine, "POST", "/v1/videos", {"prompt": ""})[0] == 400


def test_palette_method_receives_release_files(served):
    engine = served("palette", "palette_engine")
    body = {"prompt": "sea", "size": "256x256", "assets": {
        "data": {"palette": ["#001122"], "extra": "sea.txt"},
        "text": {"sea.txt": "#ffffff"}}}
    status, _, raw = _call(engine, "POST", "/v1/images/generations", body)
    assert status == 200 and json.loads(raw)["data"][0]["b64_json"]
    body["assets"].pop("text")
    assert _call(engine, "POST", "/v1/images/generations", body)[0] == 422
    body["assets"] = {"unrecognized": True}
    assert _call(engine, "POST", "/v1/images/generations", body)[0] == 400
