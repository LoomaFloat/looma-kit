"""Третий круг исправлений перехода (часть З): находки «РЕВЬЮ ВТОРОГО КРУГА
ИСПРАВЛЕНИЙ (04.12.2026)» в kit. Каждый тест падал на коде до исправления."""

from __future__ import annotations

import types

import loomafloat
from loomafloat import cli, ops
from loomafloat.mcp import Server


class Stub:
    """Kit без сети: каталог знает один рецепт-граф, задание заводится сразу."""

    key = "looma_sk_test"

    def __init__(self, kind="image"):
        self.kind = kind
        self.made = []

    def models(self, model=None):
        return [{"id": "anna/portrait", "kind": self.kind}]

    def job_create(self, kind, body):
        self.made.append((kind, body))
        return types.SimpleNamespace(id="img_1", doc={"id": "img_1", "status": "queued",
                                                       "type": kind})

    def run(self, *args, **kwargs):
        raise AssertionError("рецепт-граф изображений не идёт в run")


def test_п33_mcp_async_граф_ставит_задание():
    stub = Stub()
    answer = Server(looma=stub).looma_call(model="anna/portrait", text="рыжий кот",
                                           **{"async": True})
    assert stub.made == [("image", {"model": "anna/portrait", "prompt": "рыжий кот"})]
    assert answer["job"]["id"] == "img_1" and "looma_job id=img_1" in answer["next"]


def test_п34_задание_изображения_размер_и_тип():
    doc = {"id": "img_1", "status": "succeeded", "type": "image",
           "result": {"url": "/v1/images/img_1/content"},
           "detail": {"bytes": 519, "model": "anna/portrait"}}
    lines = ops.job_lines(doc)
    assert not any("ответ службы" in line for line in lines), lines
    assert any("изображение, 519 байт" in line for line in lines), lines
    assert ops.size_text(None) == "размер неизвестен" and ops.size_text(0) == "размер неизвестен"


def test_п34_out_в_существующую_папку(tmp_path):
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 8
    assert cli._out_path(str(tmp_path), "img_1", png) == tmp_path / "img_1.png"
    assert cli._out_path(str(tmp_path / "x.png"), "img_1", png) == tmp_path / "x.png"
    assert cli._out_path(str(tmp_path), "vid_1", b"\x00\x00\x00\x18ftypmp42") == \
        tmp_path / "vid_1.mp4"


def test_п30_повторное_присоединение_словами():
    lines = ops.attached_lines({"build": "looma/vllm", "already": True, "label": "x"},
                               "Qwen/Qwen3-8B", "looma/vllm")
    assert lines[0] == "сборка looma/vllm уже присоединена к модели Qwen/Qwen3-8B: вторая не нужна"


def test_п36_номер_kit_093():
    assert loomafloat.__version__ == "0.9.3"


def test_mcp_граф_со_своим_api_и_input_идёт_в_run():
    """Как CLI: рецепт-граф вида api с полями входа зовут через /v1/run, а не
    чатом."""
    ran = []

    class Api(Stub):
        def run(self, model, path, **kwargs):
            ran.append((model, path, kwargs.get("body")))
            return types.SimpleNamespace(status=200, headers={"content-type": "application/json"},
                                         text='{"ok": true}', content=b'{"ok": true}')

        def chat(self, *args, **kwargs):
            raise AssertionError("граф со своим API не чат")

    answer = Server(looma=Api(kind="api")).looma_call(model="anna/portrait",
                                                      input={"steps": 4})
    assert ran == [("anna/portrait", "/", {"steps": 4})] and answer["status"] == 200


def test_mcp_job_out_в_папку(tmp_path):
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 8

    class Done:
        id = "img_7"
        doc = {"id": "img_7", "status": "succeeded", "type": "image",
               "result": {"url": "/v1/images/img_7/content"}}

        def content(self):
            return png

        def wait(self, **kwargs):
            return self

    class Jobs(Stub):
        def job(self, job_id):
            return Done()

    doc = Server(looma=Jobs()).looma_job(id="img_7", out=str(tmp_path))
    assert (tmp_path / "img_7.png").read_bytes() == png and doc["saved"].endswith("img_7.png")


def test_out_path_avif_и_heic(tmp_path):
    assert cli._out_path(str(tmp_path), "i", b"\x00\x00\x00\x1cftypavif") == tmp_path / "i.avif"
    assert cli._out_path(str(tmp_path), "i", b"\x00\x00\x00\x18ftypheic") == tmp_path / "i.heic"
