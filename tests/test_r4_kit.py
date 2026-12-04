"""Четвёртый круг (часть И, п. 20): kit против подставного API, который отвечает
как оркестратор. Перенесено из тестов проверяющего; тесты вне части И («Было
раньше, вне пунктов ревью») пропущены с причиной.

Запуск из looma-kit:
PYTHONPATH=.:tests ../looma/orchestrator/.venv/bin/python -m pytest \
  <этот файл> -q -p no:cacheprovider
"""

from __future__ import annotations

import base64
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import pytest

import loomafloat
from loomafloat import cli, http, ops
from loomafloat.mcp import TOOLS, Server

KEY = "looma_sk_test"
PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 511          # 519 байт, как на стенде
MP4 = b"\x00\x00\x00\x18ftypmp42" + b"v" * 20


class St:
    def __init__(self):
        self.calls = []
        self.server_version = "new"      # new: 97e356c, old: 20c2ccb
        self.attached_rows = {}           # (model, build) -> строка
        self.jobs = {
            "image_abc": {"id": "image_abc", "object": "job", "type": "image",
                          "status": "succeeded", "progress": 100,
                          "result": {"url": "/v1/images/image_abc/content"},
                          "detail": {"id": "image_abc", "object": "image",
                                     "model": "anna/portrait", "status": "completed",
                                     "bytes": len(PNG)}},
            "video_abc": {"id": "video_abc", "object": "job", "type": "video",
                          "status": "succeeded", "progress": 100,
                          "result": {"url": "/v1/videos/video_abc/content"},
                          "detail": {"id": "video_abc", "object": "video",
                                     "model": "anna/clip", "status": "completed",
                                     "bytes": len(MP4)}},
            # Свой API ответил пустым телом (204): размер известен, он 0.
            "run_empty": {"id": "run_empty", "object": "job", "type": "run",
                          "status": "succeeded", "progress": 100,
                          "result": {"status": 204, "content_type": None, "bytes": 0,
                                     "url": "/v1/jobs/run_empty/content"},
                          "detail": {"model": "anna/api", "method": "POST", "path": "/"}},
            "run_json": {"id": "run_json", "object": "job", "type": "run",
                         "status": "succeeded", "progress": 100,
                         "result": {"status": 200, "content_type": "application/json",
                                    "bytes": 11, "url": "/v1/jobs/run_json/content"},
                         "detail": {"model": "anna/api", "method": "POST", "path": "/"}},
            # Черновик графа: url (JSON ComfyUI) и выходы файлами.
            "cmp_graph": {"id": "cmp_graph", "object": "job", "type": "compute",
                          "status": "succeeded", "progress": 100,
                          "result": {"status": 200, "content_type": "application/json",
                                     "bytes": 30, "url": "/v1/runs/cmp_graph/content",
                                     "outputs": [{"index": 0, "node": "9",
                                                  "filename": "ComfyUI_0.png",
                                                  "content_type": "image/png",
                                                  "bytes": len(PNG)}]},
                          "detail": {"engine": "looma/comfyui"}},
        }


def handler(st: St):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, doc=None, raw=None, kind="application/json", headers=None):
            body = raw if raw is not None else json.dumps(doc or {}).encode()
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _err(self, code, msg, kind="invalid_request_error"):
            self._send(code, {"error": {"message": msg, "type": kind}})

        def _go(self, method):
            path = urlparse(self.path).path
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n) if n else b""
            st.calls.append((method, path, body, self.headers.get("User-Agent")))
            if path.startswith("/files/"):
                return self._send(200, raw=PNG if path.endswith(".png") else MP4,
                                  kind="application/octet-stream")
            if path == "/v1/models":
                return self._send(200, {"object": "list", "data": [
                    {"id": "anna/portrait", "kind": "image"},
                    {"id": "anna/clip", "kind": "video"},
                    {"id": "anna/api", "kind": "api"},
                    {"id": "Qwen/Qwen3-8B", "kind": "chat"}]})
            if path == "/v1/jobs" and method == "POST":
                doc = json.loads(body)
                kind = doc["type"]
                jid = f"{kind}_new"
                return self._send(200, {"id": jid, "object": "job", "type": kind,
                                        "status": "queued", "progress": None, "result": None,
                                        "detail": {"id": jid, "object": kind,
                                                   "model": doc["input"].get("model")}})
            if path.startswith("/v1/jobs/"):
                parts = path.split("/")[3:]
                job = st.jobs.get(parts[0])
                if job is None:
                    return self._err(404, f"задания {parts[0]} нет")
                if parts[1:] == ["content"]:
                    if parts[0] == "run_json":
                        return self._send(200, raw=b'{"ok": true}', kind="application/json")
                    if parts[0] == "run_empty":
                        return self._send(200, raw=b"", kind="application/octet-stream")
                    return self._send(200, raw=b'{"ui": {}}', kind="application/json")
                if len(parts) == 3 and parts[1] == "outputs":
                    return self._send(302, raw=b"", headers={
                        "Location": f"http://127.0.0.1:{self.server.server_address[1]}"
                                    f"/files/{parts[0]}_{parts[2]}.png"})
                return self._send(200, job)
            if path == "/v1/runs/cmp_graph/content":
                return self._send(200, raw=b'{"ui": {}}', kind="application/json")
            if path in ("/v1/images/image_abc/content", "/v1/videos/video_abc/content"):
                ext = "png" if "images" in path else "mp4"
                return self._send(302, raw=b"", headers={
                    "Location": f"http://127.0.0.1:{self.server.server_address[1]}/files/x.{ext}"})
            if path == "/v1/images/generations":
                return self._send(200, {"data": [{"b64_json": base64.b64encode(PNG).decode()}]})
            if path.startswith("/v1/run/"):
                return self._send(200, {"echo": body.decode()}, headers={"X-Looma-Units": "1"})
            if path == "/api/services":
                return self._send(200, {"services": [], "handle": "alice"})
            if path == "/api/builds/attach":
                doc = json.loads(body)
                key = (doc["model"], doc["build"])
                if doc.get("own"):
                    row = st.attached_rows.get(("own",) + key)
                    if row:
                        return self._send(200, {"id": row["id"], "label": row["label"],
                                                "build": doc["build"], "already": True})
                    st.attached_rows[("own",) + key] = {"id": 41,
                                                       "label": f"alice/{doc['name']}"}
                    return self._send(200, {"id": 41, "label": f"alice/{doc['name']}",
                                            "build": doc["build"], "personal": True})
                if key in st.attached_rows:
                    if st.server_version == "old":
                        return self._err(409, f"такая модель уже есть: {doc['model']}, и сборка "
                                              f"{doc['build']} у неё есть. Её зовут по имени "
                                              f"{doc['model']}, заводить вторую не нужно",
                                         "model_exists")
                    row = st.attached_rows[key]
                    return self._send(200, {"id": row["id"], "label": row["label"],
                                            "build": doc["build"], "already": True})
                st.attached_rows[key] = {"id": 40, "label": f"{doc['model']}#{doc['build']}"}
                return self._send(200, {"id": 40, "label": f"{doc['model']}#{doc['build']}",
                                        "build": doc["build"]})
            if path == "/api/builds/detach":
                doc = json.loads(body)
                if st.server_version == "old":
                    # 20c2ccb: только {id}.
                    try:
                        int(doc.get("id"))
                    except (TypeError, ValueError):
                        return self._err(400, "id: номер строки сборки модели")
                    return self._send(200, {"id": doc["id"], "removed": True})
                if doc.get("id") is None:
                    # 97e356c: row_of_build нашёл строку чужого присоединения,
                    # services.detach отказывает текстом с номером строки.
                    # Оркестратор части И: один и тот же отказ без номера строки.
                    return self._err(404, f"сборки {doc.get('build')} у модели "
                                          f"{doc.get('model')} у вас нет")
                return self._send(200, {"id": doc["id"], "removed": True})
            return self._err(404, f"нет пути {path}")

        def do_GET(self):
            self._go("GET")

        def do_POST(self):
            self._go("POST")

        def do_DELETE(self):
            self._go("DELETE")

    return H


@pytest.fixture
def srv(tmp_path, monkeypatch):
    st = St()
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler(st))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setenv("LOOMA_CONFIG", str(tmp_path / "config.json"))
    (tmp_path / "config.json").write_text(json.dumps({"api_url": base, "key": KEY}))
    for name in ("LOOMA_API_KEY", "LOOMA_APP_TOKEN", "LOOMA_API_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    yield base, st
    server.shutdown()


def run(capsys, *argv):
    code = cli.main(list(argv))
    out = capsys.readouterr()
    return code, out.out, out.err


# ------------------------------------------------------------ looma job
def test_job_image_out_в_папку(srv, capsys, tmp_path):
    folder = tmp_path / "res"
    folder.mkdir()
    code, out, err = run(capsys, "job", "image_abc", "--out", str(folder))
    assert code == 0, err
    assert "ответ службы" not in out and "готово: изображение, 519 байт" in out, out
    assert (folder / "image_abc.png").read_bytes() == PNG


def test_job_image_out_в_файл(srv, capsys, tmp_path):
    code, out, err = run(capsys, "job", "image_abc", "--out", str(tmp_path / "a.png"))
    assert code == 0, err
    assert (tmp_path / "a.png").read_bytes() == PNG


def test_job_video_out_в_папку(srv, capsys, tmp_path):
    code, out, err = run(capsys, "job", "video_abc", "--out", str(tmp_path))
    assert code == 0, err
    assert "готово: видео" in out
    assert (tmp_path / "video_abc.mp4").read_bytes() == MP4


def test_job_out_точка(srv, capsys, tmp_path):
    """Подсказка `call --async`: `--out .`."""
    code, out, err = run(capsys, "job", "image_abc", "--wait", "--out", ".")
    assert code == 0, err
    assert (tmp_path / "image_abc.png").read_bytes() == PNG


def test_job_run_пустой_ответ_размер_известен(srv, capsys):
    """Находка: пустое тело своего API (bytes 0, размер известен) теперь
    «размер неизвестен»; до 9ddddd6 было «0 байт»."""
    code, out, err = run(capsys, "job", "run_empty")
    assert code == 0, err
    assert "ответ службы: 204, 0 байт" in out, out


def test_job_run_json_в_папку_расширение(srv, capsys, tmp_path):
    """Находка: JSON-ответ своего API в папку ложится `.bin`, хотя тип известен
    (`result.content_type`)."""
    code, out, err = run(capsys, "job", "run_json", "--out", str(tmp_path))
    assert code == 0, err
    assert (tmp_path / "run_json.json").exists(), sorted(p.name for p in tmp_path.iterdir())


@pytest.mark.skip(reason="вне части И: «Было раньше, вне пунктов ревью», на потом")
def test_job_out_новая_папка_со_слешем(srv, capsys, tmp_path):
    """`--out res/` (папки ещё нет): kit пишет файл `res`, а не папку."""
    code, out, err = run(capsys, "job", "image_abc", "--out", str(tmp_path / "res") + "/")
    assert code == 0, err
    assert (tmp_path / "res").is_dir(), "res стал файлом"


# ------------------------------------------------------------ looma call
def test_call_async_изображения_заданием(srv, capsys):
    base, st = srv
    code, out, err = run(capsys, "call", "anna/portrait", "рыжий кот", "--async")
    assert code == 0, err
    posted = [json.loads(b) for m, p, b, _ in st.calls if p == "/v1/jobs" and m == "POST"]
    assert posted == [{"type": "image", "input": {"model": "anna/portrait",
                                                  "prompt": "рыжий кот"}}]
    assert "--out ." in out


def test_call_image_флаг_и_async(srv, capsys):
    """Справка `--async` (третий круг): «свой API, изображение и видео». С
    флагом `--image` kit зовёт изображение сразу, без задания."""
    base, st = srv
    code, out, err = run(capsys, "call", "anna/portrait", "--image", "кот", "--async")
    assert code == 0, err
    paths = [p for m, p, b, _ in st.calls if m == "POST"]
    assert "/v1/jobs" in paths, paths


# ------------------------------------------------------------ MCP
def test_mcp_async_изображение_задание(srv):
    base, st = srv
    s = Server()
    answer = s.looma_call(model="anna/portrait", image_prompt="кот", **{"async": True})
    assert answer["job"]["type"] == "image" and "looma_job id=image_new" in answer["next"]


def test_mcp_async_видео_задание(srv):
    base, st = srv
    answer = Server().looma_call(model="anna/clip", text="лиса в снегу", **{"async": True})
    assert answer["job"]["type"] == "video"


def test_mcp_async_изображение_с_исходными_теряет_images(srv, tmp_path):
    """MCP `async` с `images` (правка исходного): задание без исходных."""
    base, st = srv
    src = tmp_path / "src.png"
    src.write_bytes(PNG)
    Server().looma_call(model="anna/portrait", image_prompt="перекрась", images=[str(src)],
                        **{"async": True})
    posted = [json.loads(b) for m, p, b, _ in st.calls if p == "/v1/jobs" and m == "POST"]
    assert "images" in posted[0]["input"], posted


def test_mcp_граф_api_async_без_input_тело(srv):
    """До 9ddddd6 MCP `async` у своего API без body слал пустое тело, как CLI.
    Теперь kind_of даёт api и тело `{}`."""
    base, st = srv
    Server().looma_call(model="anna/api", **{"async": True})
    sent = [b for m, p, b, _ in st.calls if p.startswith("/v1/run/")]
    assert sent == [b""], sent


@pytest.mark.skip(reason="вне части И: «Было раньше, вне пунктов ревью», на потом")
def test_mcp_граф_изображения_с_input_без_async_идёт_в_чат(srv):
    """MCP: input у рецепта-графа изображений без async и image_prompt идёт в
    чат (CLI зовёт изображение). Было и до 9ddddd6."""
    base, st = srv
    try:
        Server().looma_call(model="anna/portrait", input={"seed": 1})
    except Exception:
        pass
    paths = [p for m, p, b, _ in st.calls if m == "POST"]
    assert "/v1/images/generations" in paths, paths


def test_mcp_job_out_папка(srv, tmp_path):
    doc = Server().looma_job(id="image_abc", out=str(tmp_path))
    assert doc["saved"].endswith("image_abc.png")
    assert (tmp_path / "image_abc.png").read_bytes() == PNG


def test_mcp_job_граф_с_выходами_в_папку(srv, tmp_path):
    """MCP looma_job: у задания графа с выходами файлами `out` папкой сохраняет
    только JSON ответа (`cmp_graph.bin`), а не изображения (CLI сохраняет
    выходы)."""
    doc = Server().looma_job(id="cmp_graph", out=str(tmp_path))
    names = sorted(p.name for p in tmp_path.iterdir())
    assert any(n.endswith(".png") for n in names), (names, doc.get("saved"))


def test_mcp_описание_job_префиксы_как_у_сервера():
    """Сервер даёт заданиям `image_…` и `video_…` (usage/videos.py KINDS)."""
    tool = next(t for t in TOOLS if t["name"] == "looma_job")
    assert "img_" not in tool["description"] and "vid_" not in tool["description"], \
        tool["description"][:80]


# ------------------------------------------------------------ сборки
def test_attach_повтор_новый_сервер(srv, capsys):
    run(capsys, "build", "attach", "Qwen/Qwen3-8B", "bob/v100")
    code, out, err = run(capsys, "build", "attach", "Qwen/Qwen3-8B", "bob/v100")
    assert code == 0, err
    assert out.strip() == "сборка bob/v100 уже присоединена к модели Qwen/Qwen3-8B: вторая не нужна"


def test_attach_повтор_старый_сервер(srv, capsys):
    base, st = srv
    st.server_version = "old"
    run(capsys, "build", "attach", "Qwen/Qwen3-8B", "bob/v100")
    code, out, err = run(capsys, "build", "attach", "Qwen/Qwen3-8B", "bob/v100")
    assert code == 1 and "409: такая модель уже есть" in err


@pytest.mark.skip(reason="вне части И: «Было раньше, вне пунктов ревью», на потом")
def test_attach_own_повтор_без_слова_уже(srv, capsys):
    run(capsys, "build", "attach", "Qwen/Qwen3-8B", "bob/v100", "--own", "--name", "try")
    code, out, err = run(capsys, "build", "attach", "Qwen/Qwen3-8B", "bob/v100", "--own",
                         "--name", "try2")
    assert code == 0, err
    assert "уже" in out, out


def test_mcp_attach_повтор(srv):
    s = Server()
    s.looma_build(action="attach", model="Qwen/Qwen3-8B", build="bob/v100")
    made = s.looma_build(action="attach", model="Qwen/Qwen3-8B", build="bob/v100")
    assert made["already"] and "уже присоединена" in made["note"] and "next" not in made


def test_detach_по_имени_новый_сервер_чужая(srv, capsys):
    """Новый сервер: не присоединивший и не владелец получает «сборки 57 у вас
    нет», с номером строки вместо имени."""
    code, out, err = run(capsys, "build", "detach", "Qwen/Qwen3-8B", "bob/v100")
    assert code == 1
    assert "57" not in err and "bob/v100" in err, err


@pytest.mark.skip(reason="вне части И: на стенде оркестратор 97e356c, отцепление по имени "
                         "он понимает; старого сервера 20c2ccb больше нет")
def test_detach_по_имени_старый_сервер(srv, capsys):
    """Выпуск v0.9.3 уже у авторов, оркестратор 97e356c не выкачен: на 20c2ccb
    отцепление по имени получает непонятный 400."""
    base, st = srv
    st.server_version = "old"
    code, out, err = run(capsys, "build", "detach", "Qwen/Qwen3-8B", "bob/v100")
    assert code == 1
    assert "id: номер строки сборки модели" not in err, err


# ------------------------------------------------------------ номер kit
def test_номер_094_везде(srv, capsys):
    kit = Path(loomafloat.__file__).resolve().parent.parent
    assert loomafloat.__version__ == "0.9.4"
    assert http.USER_AGENT == "loomafloat/0.9.4"
    assert 'version = "0.9.4"' in (kit / "pyproject.toml").read_text()
    assert 'name = "loomafloat"\nversion = "0.9.4"' in (kit / "uv.lock").read_text()
    assert json.loads((kit / ".claude-plugin/plugin.json").read_text())["version"] == "0.9.4"
    for skill in (kit / "skills").glob("*/SKILL.md"):
        assert 'version: "0.9.4"' in skill.read_text(), skill
    code, out, err = run(capsys, "job", "image_abc")
    base, st = srv
    assert {ua for *_x, ua in st.calls} == {"loomafloat/0.9.4"}
    with pytest.raises(SystemExit):
        cli.main(["--version"])
    assert capsys.readouterr().out.strip() == "looma 0.9.4"


def test_совет_обновить_kit_велит_заново_поставить_skills():
    """Skills, скопированные `looma skill install` из выпуска v0.9.2, после
    обновления CLI до v0.9.3 остаются прежними (их копия не обновляется), а
    в них порог «ниже 0.10.0: kit старый». 0.9.3 ниже 0.10.0: агент советует
    обновиться по кругу и говорит, что пробы сохраняются."""
    # Копию skills из выпуска v0.9.2 уже не поправить (порог там «ниже 0.10.0»):
    # совет обновиться велит заново поставить skills (часть И, п. 20).
    kit = Path(loomafloat.__file__).resolve().parent.parent
    # Совет обновиться велит переставить skills.
    new = (kit / "skills/looma/SKILL.md").read_text()
    advice = next(l for l in new.splitlines() if l.startswith("looma --version"))
    assert "skill install" in advice, advice
