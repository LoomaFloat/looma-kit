"""Kit: рецепт-документ и языки вызова (задание «Обобщение рецептов и
языков», 07.12.2026).

Рецепт-документ — JSON и файлы для движка автора; движок проверяет его при
сохранении, отказ движка приходит словами. Модель на движке автора отвечает
на всех языках движка: `looma call` выбирает язык по `kinds` из каталога, а
`--embed` и `--rerank` зовут эмбеддинги и rerank.
"""

from __future__ import annotations

import base64
import json

import pytest

import fake_api
from loomafloat import Looma, LoomaError, cli, ops
from test_cli import api, login, run  # noqa: F401


def named(state, handle="alice"):
    state.handle = handle


def test_документ_заводится_с_файлами_и_проверкой(api, capsys, tmp_path):  # noqa: F811
    base, state = api
    login(base, capsys)
    named(state)
    doc = tmp_path / "style.json"
    doc.write_text(json.dumps({"palette": ["#000", "#fff"]}))
    cube = tmp_path / "look.cube"
    cube.write_bytes(b"LUT")
    code, out, err = run(capsys, "recipe", "add", "style", "--base", "alice/paint",
                         "--document", str(doc), "--file", f"look.cube={cube}",
                         "--weights", "bob/lora@2", "--price", "image=0.05")
    assert code == 0, err
    sent = state.documents[-1]
    assert sent["kind"] == "document" and sent["model"] == "alice/paint"
    assert sent["document"] == {"palette": ["#000", "#fff"]}
    assert base64.b64decode(sent["files"]["look.cube"]["base64"]) == b"LUT"
    assert sent["weights"] == ["bob/lora@2"] and sent["price"] == {"price_image": 5}
    assert "alice/style: версия 1, документ; проверка: движок проверил" in out
    assert "изображения (--image)" in out and "свой API" in out

    # Отказ движка — словами, версия не сохраняется.
    doc.write_text(json.dumps({"bad": True}))
    code, _out, err = run(capsys, "recipe", "add", "style", "--base", "alice/paint",
                          "--document", str(doc))
    assert code == 1 and "палитра пуста" in err and "Версия не сохранена" in err


def test_цель_документа_одна_и_без_чужих_флагов(api, capsys, tmp_path):  # noqa: F811
    base, state = api
    login(base, capsys)
    named(state)
    doc = tmp_path / "d.json"
    doc.write_text("{}")
    code, _out, err = run(capsys, "recipe", "add", "x", "--document", str(doc))
    assert code == 1 and "--base автор/модель" in err and "--engine" in err
    code, _out, err = run(capsys, "recipe", "add", "x", "--document", str(doc), "--base", "a/b",
                          "--engine", "bob/painter")
    assert code == 1 and "что-то одно" in err
    code, _out, err = run(capsys, "recipe", "add", "x", "--document", str(doc), "--base", "a/b",
                          "--preset", "p.json")
    assert code == 1 and "у документа нет --preset" in err
    doc.write_text("{не json")
    code, _out, err = run(capsys, "recipe", "add", "x", "--document", str(doc), "--base", "a/b")
    assert code == 1 and "не JSON" in err
    code, _out, err = run(capsys, "recipe", "add", "x", "--document", str(tmp_path / "нет.json"),
                          "--base", "a/b")
    assert code == 1 and "файла документа нет" in err
    doc.write_text("{}")
    code, _out, err = run(capsys, "recipe", "add", "x", "--document", str(doc), "--base", "a/b",
                          "--file", "без-пути")
    assert code == 1 and "имя=путь" in err
    # Цель — движок без весов: считают его общие реплики.
    doc.write_text('{"steps": 4}')
    code, out, err = run(capsys, "recipe", "add", "direct", "--engine", "bob/painter",
                         "--document", str(doc))
    assert code == 0, err
    assert state.documents[-1]["engine"] == "bob/painter" and "model" not in state.documents[-1]


def test_проверка_показ_и_документ_в_файл(api, capsys, tmp_path):  # noqa: F811
    base, state = api
    login(base, capsys)
    named(state)
    doc = tmp_path / "style.json"
    doc.write_text(json.dumps({"palette": ["#123"]}))
    assert run(capsys, "recipe", "add", "style", "--base", "alice/paint",
               "--document", str(doc))[0] == 0
    code, out, err = run(capsys, "recipe", "check", "alice/style@1")
    assert code == 0, err
    assert state.rechecks[-1] == {"version": 1}
    assert "alice/style@1: не проверена: реплика не поднялась" in out
    code, out, err = run(capsys, "recipe", "show", "alice/style")
    assert code == 0, err
    assert "цель: модель alice/paint" in out and "зовут на языках: изображения" in out
    assert '"#123"' in out, "документ показан целиком"
    saved = tmp_path / "back.json"
    code, out, _err = run(capsys, "recipe", "show", "alice/style", "--out", str(saved))
    assert code == 0 and json.loads(saved.read_text()) == {"palette": ["#123"]}


def test_sdk_рецепт_документ(api, tmp_path):  # noqa: F811
    base, state = api
    named(state)
    looma = Looma(api_url=base, key=fake_api.KEY)
    made = looma.recipes.add("style", base="alice/paint", document={"a": 1},
                             files={"x.txt": b"xyz", "old.bin": {"sha256": "b" * 64}})
    assert made["kind"] == "document" and made["version"] == 1
    sent = state.documents[-1]
    assert sent["files"]["x.txt"] == {"base64": base64.b64encode(b"xyz").decode()}
    assert sent["files"]["old.bin"] == {"sha256": "b" * 64}
    assert looma.recipes.document("alice/style@1")["document"] == {"a": 1}
    assert looma.recipes.check("alice/style")["state"] == "unchecked"
    with pytest.raises(LoomaError, match="палитра пуста"):
        looma.recipes.add("style", base="alice/paint", document={"bad": True})


def test_sdk_векторы_числами_черновик_и_файл_по_отпечатку(api):  # noqa: F811
    base, state = api
    named(state)
    looma = Looma(api_url=base, key=fake_api.KEY)
    state.embed_numbers = True
    assert looma.embed("alice/vec", ["кот", "собака"]) == [[3.0, 0.5], [6.0, 0.5]]
    looma.recipes.add("style", base="alice/paint", document={"a": 1},
                      files={"old.bin": "sha256:" + "c" * 64})
    assert state.documents[-1]["files"]["old.bin"] == {"sha256": "c" * 64}
    assert looma.recipes.document("alice/style@черновик")["version"] == 1


def test_call_на_языках_движка(api, capsys):  # noqa: F811
    base, state = api
    login(base, capsys)
    state.models = [{"id": "alice/vec", "kind": "embedding", "kinds": ["embedding", "api"]},
                    {"id": "alice/rank", "kind": "rerank", "kinds": ["rerank", "api"]}]
    code, out, err = run(capsys, "call", "alice/vec", "привет")
    assert code == 0, err
    assert state.embeds[-1]["model"] == "alice/vec" and "векторов 1, длина 2" in out
    code, out, err = run(capsys, "call", "alice/rank", "кот")
    assert code == 1 and "--rerank" in err
    code, out, err = run(capsys, "call", "alice/rank", "--rerank", "кот", "--doc", "кот",
                         "--doc", "большой дом")
    assert code == 0, err
    assert state.reranks[-1]["documents"] == ["кот", "большой дом"]
    assert out.splitlines()[0].strip().endswith("большой дом")
    code, _out, err = run(capsys, "call", "alice/rank", "--rerank", "кот")
    assert code == 1 and "--doc" in err
    assert ops.kinds_of(Looma(api_url=base, key=fake_api.KEY), "alice/vec") == \
        ["embedding", "api"]


def test_доля_движка_и_подсказки_языков():
    assert ops.fee_of(["image=0.5", "second=0.1", "call=1"]) == \
        {"price_image": 50, "price_second": 10, "price_call": 100}
    line = ops.language_calls(["image", "embedding"], "bob/<имя>")
    assert "--image" in line and "--embed" in line and "--path" in line
    assert "чат" not in line, "языки только объявленные"
    assert ops.language_calls([], "bob/x").endswith("свой API `looma call bob/x --path /путь`")
    assert ops.check_text({"state": "refused", "text": "нет"}) == "движок отклонил: нет"
    assert "--rerank" in ops.kinds_text(["rerank"])


def test_справка_cli_называет_документ_и_языки(capsys):
    with pytest.raises(SystemExit):
        cli.main(["recipe", "--help"])
    text = capsys.readouterr().out
    assert "--document" in text and "check" in text and "--weights" in text
    with pytest.raises(SystemExit):
        cli.main(["call", "--help"])
    text = capsys.readouterr().out
    assert "--embed" in text and "--rerank" in text and "--doc" in text


def test_mcp_документ_и_языки(tmp_path):
    from test_mcp import Session

    server, state = fake_api.start()
    s = Session(f"http://127.0.0.1:{server.server_port}", tmp_path)
    try:
        s.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                 "clientInfo": {"name": "test", "version": "0"}})
        state.handle = "alice"
        tools = {t["name"]: t for t in s.request("tools/list")["result"]["tools"]}
        assert "check" in tools["looma_recipe"]["inputSchema"]["properties"]["action"]["enum"]
        assert {"embed", "rerank", "documents", "video_prompt"} <= \
            set(tools["looma_call"]["inputSchema"]["properties"])
        (tmp_path / "d.json").write_text('{"palette": ["#000"]}')
        (tmp_path / "a.txt").write_text("abc")
        error, made = s.tool("looma_recipe", action="add", name="style", base="alice/paint",
                             document=str(tmp_path / "d.json"),
                             files={"a.txt": str(tmp_path / "a.txt")})
        assert not error, made
        assert made["kind"] == "document" and state.documents[-1]["document"] == \
            {"palette": ["#000"]}
        error, text = s.tool("looma_recipe", action="add", name="style", base="alice/paint",
                             document={"bad": True})
        assert error and "палитра пуста" in str(text)
        error, text = s.tool("looma_recipe", action="add", name="style", document={})
        assert error and "что-то одно" in str(text)
        error, shown = s.tool("looma_recipe", action="show", ref="alice/style")
        assert not error and shown["document"] == {"palette": ["#000"]}
        error, checked = s.tool("looma_recipe", action="check", ref="alice/style")
        assert not error and checked["state"] == "unchecked"
        error, vectors = s.tool("looma_call", model="alice/vec", embed="кот")
        assert not error and vectors["dimensions"] == 2
        error, ranked = s.tool("looma_call", model="alice/rank", rerank="кот",
                               documents=["кот", "дом"])
        assert not error and len(ranked["ranked"]) == 2
        error, text = s.tool("looma_call", model="alice/rank", rerank="кот")
        assert error and "documents" in str(text)
    finally:
        s.close()
        server.shutdown()
