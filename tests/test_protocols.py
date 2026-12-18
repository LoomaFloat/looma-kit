"""Стандартные протоколы движков."""

from __future__ import annotations

import json

import pytest

import fake_api
from loomafloat import Looma, cli, ops
from test_cli import api, login, run  # noqa: F401


def named(state, handle="alice"):
    state.handle = handle


def test_sdk_векторы_числами_черновик_и_файл_по_отпечатку(api):  # noqa: F811
    base, state = api
    named(state)
    looma = Looma(api_url=base, key=fake_api.KEY)
    state.embed_numbers = True
    assert looma.embed("alice/vec", ["кот", "собака"]) == [[3.0, 0.5], [6.0, 0.5]]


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
    assert "--rerank" in ops.kinds_text(["rerank"])


def test_справка_cli_называет_документ_и_языки(capsys):
    with pytest.raises(SystemExit):
        cli.main(["address", "--help"])
    text = capsys.readouterr().out
    assert "--document" not in text and "check" not in text and "submit" not in text
    with pytest.raises(SystemExit):
        cli.main(["call", "--help"])
    text = capsys.readouterr().out
    assert "--embed" in text and "--rerank" in text and "--doc" in text
