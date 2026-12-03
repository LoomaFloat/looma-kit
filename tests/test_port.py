"""Looma-версия проекта в `.looma/project`: исходник автора не меняется.

Перенос (skill looma-port, движок looma-engine) правит код. Правки идут в
копию с собственной историей git; исходник остаётся как был, новые правки
исходника приходят в копию слиянием (`looma port sync`).
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from loomafloat import cli, mcp, ops, port

pytestmark = pytest.mark.skipif(not port.has_git(), reason="нужен git")


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          cwd=cwd, capture_output=True, text=True, check=True)
    return done.stdout.strip()


def tree_hash(root: Path) -> str:
    """Отпечаток исходника без папки .looma: имена и содержимое файлов."""
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if relative.startswith(".looma") or relative.startswith(".git/") or not path.is_file():
            continue
        digest.update(relative.encode() + b"\0" + path.read_bytes())
    return digest.hexdigest()


def project(tmp_path: Path, *, with_git: bool = True) -> Path:
    root = tmp_path / "shop"
    (root / "app").mkdir(parents=True)
    (root / "app" / "main.py").write_text("print('магазин')\n", encoding="utf-8")
    (root / "README.md").write_text("Магазин\n", encoding="utf-8")
    (root / "node_modules" / "left-pad").mkdir(parents=True)
    (root / "node_modules" / "left-pad" / "index.js").write_text("x", encoding="utf-8")
    (root / ".venv").mkdir()
    (root / ".venv" / "pyvenv.cfg").write_text("x", encoding="utf-8")
    (root / ".env").write_text("OPENAI_API_KEY=секрет\n", encoding="utf-8")
    (root / "build").mkdir()
    (root / "build" / "out.txt").write_text("собрано", encoding="utf-8")
    (root / ".gitignore").write_text("build/\n.env\n", encoding="utf-8")
    if with_git:
        git(root, "init", "-q")
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", "начало")
    return root


def test_копия_в_looma_project_исходник_не_меняется(tmp_path, monkeypatch):
    monkeypatch.setattr(port, "MAX_FILE", 40)
    root = project(tmp_path)
    (root / "data.bin").write_bytes(b"0" * 64)
    git(root, "add", "data.bin")
    git(root, "commit", "-q", "-m", "данные")
    before = tree_hash(root)

    done = port.init(root)

    copy = root / ".looma" / "project"
    assert done["project"] == str(copy) and done["git"] and done["snapshot"]
    assert (copy / "app" / "main.py").read_text(encoding="utf-8") == "print('магазин')\n"
    assert not (copy / "node_modules").exists() and not (copy / ".venv").exists()
    assert not (copy / "build").exists(), "игнорируемое git исходника не копируется"
    assert any(s.startswith("data.bin") for s in done["skipped"]), "большой файл назван"
    assert (copy / ".env").is_file() and done["local"] == [".env"]
    assert ".env" not in git(copy, "ls-files").split(), "секреты не в истории копии"
    assert git(copy, "rev-parse", "original") == git(copy, "rev-parse", "HEAD")
    assert tree_hash(root) == before, "исходник не изменился"
    assert git(root, "status", "--porcelain") == "", "git исходника папку .looma не видит"
    origin = json.loads((root / ".looma" / "origin.json").read_text(encoding="utf-8"))
    assert origin["source"] == str(root.resolve()) and origin["source_git"]["commit"]

    with pytest.raises(port.PortError, match="уже есть"):
        port.init(root)
    with pytest.raises(port.PortError, match="сама Looma-версия"):
        port.init(copy)


def test_проект_без_git(tmp_path):
    """Исходник не в git: копия всё равно со своей историей, .gitignore учтён."""
    root = project(tmp_path, with_git=False)
    port.init(root)
    copy = root / ".looma" / "project"
    assert (copy / "app" / "main.py").is_file() and not (copy / "build").exists()
    assert not (copy / "node_modules").exists()
    assert git(copy, "log", "--format=%s") == "Исходник проекта как был"
    assert not (root / ".git").exists(), "в исходнике git не заводится"


def test_без_программы_git_копия_без_истории(tmp_path, monkeypatch):
    root = project(tmp_path, with_git=False)
    monkeypatch.setattr(port, "has_git", lambda: False)
    done = port.init(root)
    copy = root / ".looma" / "project"
    assert not done["git"] and (copy / "app" / "main.py").is_file()
    assert not (copy / ".git").exists() and not (copy / "node_modules").exists()
    with pytest.raises(port.PortError, match="без git"):
        port.sync(root)


def test_статус_и_слияние_правок_исходника(tmp_path):
    root = project(tmp_path)
    port.init(root)
    copy = root / ".looma" / "project"

    # Перенос: свой манифест и правка кода в копии.
    (copy / "looma.yaml").write_text("name: shop\n", encoding="utf-8")
    (copy / "app" / "main.py").write_text("print('магазин на площадке')\n", encoding="utf-8")
    state = port.status(root)
    assert state["exists"] and len(state["uncommitted"]) == 2
    with pytest.raises(port.PortError, match="незакоммиченные"):
        port.sync(root)
    git(copy, "add", "-A")
    git(copy, "commit", "-q", "-m", "перенос")

    # Автор правит исходник дальше.
    (root / "README.md").write_text("Магазин, версия 2\n", encoding="utf-8")
    (root / "app" / "cart.py").write_text("CART = []\n", encoding="utf-8")
    state = port.status(copy)          # из самой копии тоже понятно, где исходник
    assert {r["file"] for r in state["ported"]} == {"looma.yaml", "app/main.py"}
    assert {r["file"]: r["change"] for r in state["source_changed"]} == \
        {"README.md": "изменён", "app/cart.py": "добавлен"}

    done = port.sync(root)
    assert done["merged"] and not done["conflicts"]
    assert (copy / "app" / "cart.py").read_text(encoding="utf-8") == "CART = []\n"
    assert (copy / "app" / "main.py").read_text(encoding="utf-8") == \
        "print('магазин на площадке')\n", "правка переноса осталась"
    assert port.status(root)["source_changed"] == []
    assert port.sync(root)["changed"] == []

    # Та же строка поменялась и там, и там: конфликт назван, слияние ждёт.
    (root / "app" / "main.py").write_text("print('магазин 3')\n", encoding="utf-8")
    clash = port.sync(root)
    assert clash["conflicts"] == ["app/main.py"] and not clash["merged"]


def test_деплой_и_имя_сервиса_из_исходной_папки(tmp_path, monkeypatch):
    root = project(tmp_path)
    port.init(root)
    (root / ".looma" / "project" / "looma.yaml").write_text("name: shop\n", encoding="utf-8")
    found, switched = ops.service_root(root)
    assert switched and found == (root / ".looma" / "project").resolve()
    monkeypatch.chdir(root)
    assert cli._app_name(type("A", (), {"app": None})()) == "shop"
    # Свой looma.yaml в исходнике главнее: автор сам так решил.
    (root / "looma.yaml").write_text("name: shop-own\n", encoding="utf-8")
    assert ops.service_root(root) == (root.resolve(), False)


def test_команда_и_инструмент_mcp(tmp_path, capsys):
    root = project(tmp_path)
    assert cli.main(["port", "init", str(root)]) in (0, None)
    out = capsys.readouterr().out
    assert "Looma-версия проекта" in out and "Исходник не меняется" in out
    assert " — " not in out
    assert cli.main(["port", "status", str(root)]) in (0, None)
    assert "исходник с тех пор не менялся" in capsys.readouterr().out

    server = mcp.Server()
    answer = server.call("looma_port", {"directory": str(root), "action": "status"})
    doc = json.loads(answer["content"][0]["text"])
    assert not answer["isError"] and doc["exists"] and doc["source_changed"] == []
    wrong = server.call("looma_port", {"directory": str(root), "action": "drop"})
    assert wrong["isError"]
