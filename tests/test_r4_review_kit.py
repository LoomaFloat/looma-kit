"""Часть И, ревью диффа (kit): находки проверяющего, каждая падала до правки.
Фейковый API из tests/test_r4_kit.py."""

from __future__ import annotations

from loomafloat import cli, ops
from loomafloat.mcp import Server

from test_r4_kit import PNG, run, srv  # noqa: F401  (фикстура)


def test_mcp_job_выходы_графа_в_новую_папку(srv, tmp_path):
    """CLI `looma job cmp_graph --out res` создаёт папку и кладёт выходы.
    MCP с тем же `out` (папки ещё нет) пишет JSON ответа в файл `res`."""
    target = tmp_path / "res"
    doc = Server().looma_job(id="cmp_graph", out=str(target))
    assert target.is_dir(), (doc.get("saved"), target.read_bytes()[:40])
    assert any(p.suffix == ".png" for p in target.iterdir())


def test_cli_job_выходы_графа_в_новую_папку(srv, capsys, tmp_path):
    """Контроль: CLI с тем же `--out` выходы сохраняет."""
    target = tmp_path / "res"
    code, out, err = run(capsys, "job", "cmp_graph", "--out", str(target))
    assert code == 0, err
    assert target.is_dir() and any(p.suffix == ".png" for p in target.iterdir())


def test_цена_рецепта_графа_за_вызов_в_looma_models():
    """/v1/models отдаёт у рецепта-графа `price_call` (п. 16 части И), а
    `looma models` её не пишет: цены у графа нет вовсе."""
    row = {"id": "anna/portrait", "kind": "image", "price_in": None, "price_out": None,
           "price_image": None, "price_second": None, "price_call": 500}
    assert "за вызов" in ops.model_price_text(row)


def test_mcp_looma_models_оставляет_price_call(srv):
    s = Server()
    s.looma.models = lambda query="": [{"id": "anna/portrait", "kind": "image",
                                        "price_call": 500}]
    rows = s.looma_models()
    assert rows[0].get("price_call") == 500, rows


def test_веса_площадки_без_размера_не_0_байт():
    """Сервер пишет 0, когда размера записи нет (weight_layers.py:755: веса,
    собранные площадкой, без DiT; `int(... or 0)` во всех видах записи).
    После п. 20 `looma weights` пишет у такой записи «0 байт»."""
    doc = {"mine": [], "adapters": [],
           "open": [{"ref": "looma/minimax-h3", "repo": "MiniMaxAI/MiniMax-H3",
                     "whole": False, "files": [], "bytes": 0, "used_by": 1}]}
    lines = ops.weight_records_lines(doc)
    assert not any("0 байт" in line for line in lines), lines
