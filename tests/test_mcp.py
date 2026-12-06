"""MCP-сервер `looma mcp`: разговор по протоколу с настоящим процессом против
подставного API — как его видит Claude Code или Cursor."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import fake_api
from loomafloat import cli, ops

DEVKIT = Path(__file__).resolve().parents[1]


class Session:
    def __init__(self, base: str, tmp_path: Path):
        env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(DEVKIT),
               "LOOMA_API_URL": base, "LOOMA_API_KEY": fake_api.KEY, "LOOMA_POLL_S": "0.05",
               "LOOMA_CONFIG": str(tmp_path / "none.json")}
        # Из другой папки: копия SDK в проекте не должна перекрыть пакет.
        self.proc = subprocess.Popen([sys.executable, "-m", "loomafloat.cli", "mcp"],
                                     cwd=str(tmp_path), env=env, stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.next_id = 0
        self.notifications = []

    def request(self, method, params=None):
        self.next_id += 1
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.next_id, "method": method,
                                          "params": params or {}}) + "\n")
        self.proc.stdin.flush()
        while True:
            line = self.proc.stdout.readline()
            assert line, self.proc.stderr.read()
            message = json.loads(line)
            if "id" not in message:
                self.notifications.append(message)
                continue
            assert message["id"] == self.next_id
            return message

    def notify(self, method):
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": method}) + "\n")
        self.proc.stdin.flush()

    def tool(self, tool_name, **arguments):
        answer = self.request("tools/call", {"name": tool_name, "arguments": arguments})["result"]
        text = answer["content"][0]["text"]
        try:
            value = json.loads(text)
        except ValueError:
            value = text
        return answer["isError"], value

    def close(self):
        self.proc.stdin.close()
        self.proc.wait(5)


@pytest.fixture
def session(tmp_path):
    server, state = fake_api.start()
    s = Session(f"http://127.0.0.1:{server.server_port}", tmp_path)
    yield s, state, tmp_path
    s.close()
    server.shutdown()


def test_handshake_tools_and_instructions(session):
    s, _state, _tmp = session
    hello = s.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                     "clientInfo": {"name": "test", "version": "0"}})["result"]
    assert hello["protocolVersion"] == "2025-06-18" and hello["serverInfo"]["name"] == "looma"
    assert "Проверь перед записью" in hello["instructions"]
    s.notify("notifications/initialized")            # без ответа
    assert s.request("ping")["result"] == {}
    tools = {t["name"]: t for t in s.request("tools/list")["result"]["tools"]}
    assert {"looma_status", "looma_deploy", "looma_check", "looma_promote", "looma_rollback",
            "looma_logs", "looma_secrets_set", "looma_destroy", "looma_init"} <= set(tools)
    assert tools["looma_destroy"]["inputSchema"]["required"] == ["app", "confirm"]
    assert s.request("nope")["error"]["code"] == -32601
    error, text = s.tool("looma_nope")
    assert error and "нет" in text
    old = s.request("initialize", {"protocolVersion": "1999-01-01"})["result"]
    assert old["protocolVersion"] == "2025-06-18"


def test_init_offers_the_templates_of_cli_help(session):
    """`looma_init` предлагает агенту те же шаблоны, что `looma init --help`.
    `telegram-bot` скрыт (реестр скрытого, раздел 5): по имени работает, но ни в
    подсказке, ни в отказе его нет."""
    s, _state, tmp = session
    s.request("initialize", {"protocolVersion": "2025-06-18"})
    tools = {t["name"]: t for t in s.request("tools/list")["result"]["tools"]}
    offered = tools["looma_init"]["inputSchema"]["properties"]["template"]["enum"]
    init = cli.parser()._subparsers._group_actions[0].choices["init"]
    hint = next(a.help for a in init._actions if "--template" in a.option_strings)
    shown = [name.strip() for name in hint.split(":", 1)[1].split(",")]
    assert sorted(offered) == sorted(shown) and "telegram-bot" not in offered
    assert set(offered) < set(ops.templates())         # каждый предложенный шаблон есть
    error, text = s.tool("looma_init", directory=str(tmp / "x"), template="nope")
    assert error and "hello" in text and "telegram-bot" not in text
    error, made = s.tool("looma_init", directory=str(tmp / "bot"), template="telegram-bot")
    assert not error and made["template"] == "telegram-bot"


def test_agent_path_init_deploy_check_promote(session):
    s, state, tmp = session
    s.request("initialize", {"protocolVersion": "2025-03-26"})
    error, made = s.tool("looma_init", directory=str(tmp / "bot"), template="assistant", name="bot")
    assert not error and "loomafloat/client.py" in made["files"]
    s.next_id += 1
    s.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": s.next_id, "method": "tools/call",
                                   "params": {"name": "looma_deploy",
                                              "arguments": {"directory": str(tmp / "bot")},
                                              "_meta": {"progressToken": "t1"}}}) + "\n")
    s.proc.stdin.flush()
    while True:
        message = json.loads(s.proc.stdout.readline())
        if "id" in message:
            break
        s.notifications.append(message)
    result = json.loads(message["result"]["content"][0]["text"])
    assert not message["result"]["isError"]
    assert result["status"] == "ready" and result["staging_url"].startswith("https://bot-staging")
    progress = [n for n in s.notifications if n["method"] == "notifications/progress"]
    assert progress and progress[0]["params"]["progressToken"] == "t1"
    error, status = s.tool("looma_status", app="bot")
    assert not error and status["environments"][1]["release"] == 1
    error, promoted = s.tool("looma_promote", app="bot")
    assert not error and promoted["prod_release"] == 1 and "looma_check" in promoted["next"]
    error, logs = s.tool("looma_logs", app="bot")
    assert not error and "строка 1" in logs
    error, published = s.tool("looma_publish", app="bot")
    assert not error and published["pending"] == 1 and not published["in_catalog"]
    assert "looma_listing" in published["next"]
    state.apps[state.app("bot")["id"]]["listing"]["versions"][0].update(
        status="rejected", reason="нет описания")
    error, seen = s.tool("looma_listing", app="bot")
    assert not error and seen["last_decision"] == {"version": 1, "status": "rejected",
                                                   "reason": "нет описания"}
    error, done = s.tool("looma_secrets_set", app="bot", values={"TOKEN": "super-secret"})
    assert not error and done["secrets"] == ["TOKEN"] and "super-secret" not in json.dumps(done)
    error, text = s.tool("looma_destroy", app="bot", confirm="other")
    assert error and "confirm" in text and state.app("bot") is not None
    error, text = s.tool("looma_destroy", app="bot", confirm="bot")
    assert not error and state.app("bot") is None


def test_agent_adds_prices_and_publishes_an_own_model(session):
    s, state, _tmp = session
    s.request("initialize", {"protocolVersion": "2025-03-26"})
    tools = {t["name"]: t for t in s.request("tools/list")["result"]["tools"]}
    assert {"looma_model_list", "looma_model_check", "looma_model_add", "looma_model_set",
            "looma_model_publish", "looma_model_unpublish", "looma_model_delete"} <= set(tools)
    assert tools["looma_model_delete"]["inputSchema"]["required"] == ["name", "confirm"]

    error, listed = s.tool("looma_model_list")
    assert not error and listed == {"handle": "", "models": []}
    error, text = s.tool("looma_model_add", name="translate", base="chat-model",
                         preset={"system": "Ты переводчик."})
    assert error and "теперь рецепт" in text, "настройку заводят рецептом"
    error, text = s.tool("looma_model_add", name="translate", base="chat-model")
    assert error and "что добавить?" in text

    error, made = s.tool("looma_model_add", name="translate", repo="anna/qwen-legal",
                         handle="anna", summary="Перевод договоров")
    assert not error and state.handle == "anna"
    assert (made["name"], made["form"]) == ("anna/translate", "веса")

    error, checked = s.tool("looma_model_check", repo="anna/qwen-legal")
    assert not error and checked["fits"] is True and checked["weights"]["pickles"] == 0
    error, heavy = s.tool("looma_model_add", name="qwen-legal", repo="anna/qwen-legal",
                          always=True)
    assert not error and heavy["form"] == "веса" and heavy["replicas"]["min"] == 1

    error, priced = s.tool("looma_model_set", name="translate", price={"price_out": 5000})
    assert not error and priced["price"] == {"price_out": 5000}
    error, text = s.tool("looma_model_set", name="translate", preset={"system": "x"})
    assert error and "looma_recipe" in text
    error, slept = s.tool("looma_model_set", name="qwen-legal", always=False)
    assert not error and slept["replicas"]["min"] == 0
    error, text = s.tool("looma_model_set", name="translate")
    assert error and "что поменять" in text

    error, pending = s.tool("looma_model_publish", name="translate")
    assert not error and pending["publication"] == "на проверке"
    error, back = s.tool("looma_model_unpublish", name="anna/translate")
    assert not error and back["publication"] == "видите только вы"
    error, text = s.tool("looma_model_delete", name="translate", confirm="translate")
    assert error and "anna/translate" in text and len(state.entries) == 2
    error, gone = s.tool("looma_model_delete", name="translate", confirm="anna/translate")
    assert not error and gone["deleted"] is True
    error, listed = s.tool("looma_model_list")
    assert [m["name"] for m in listed["models"]] == ["anna/qwen-legal"]

    # Рецепт-настройка: зовут по имени, надбавка, публикация, открыть авторам.
    error, recipe = s.tool("looma_recipe", action="add", name="tone", base="chat-model",
                           preset={"system": "Отвечай громко."}, price={"price_out": 50})
    assert not error and recipe["call"]["callable"] and recipe["call"]["price"] == \
        {"price_out": 50}
    error, recipe = s.tool("looma_recipe", action="set", ref="tone", price={})
    assert not error and recipe["call"]["price"] == {}
    error, recipe = s.tool("looma_recipe", action="publish", ref="tone")
    assert not error and recipe["call"]["review"] == "pending"
    error, recipe = s.tool("looma_recipe", action="open", ref="tone")
    assert not error and recipe["status"] == "pending"
    error, text = s.tool("looma_model_publish", name="нет такой")
    assert error and "у вас нет" in text


def test_a_failed_build_gives_the_agent_the_reason(session):
    s, state, tmp = session
    s.request("initialize", {})
    s.tool("looma_init", directory=str(tmp / "bot"), name="bot")
    state.fail_build = True
    error, result = s.tool("looma_deploy", directory=str(tmp / "bot"))
    assert not error and result["status"] == "failed"
    assert "pip failed" in result["log_tail"] and "код 1" in result["error"]


def test_errors_are_results_not_crashes(session):
    s, _state, tmp = session
    s.request("initialize", {})
    error, text = s.tool("looma_status", app="ghost")
    assert error and "нет" in text
    error, text = s.tool("looma_deploy", directory=str(tmp / "empty"))
    assert error and "looma.yaml" in text
    error, text = s.tool("looma_status")
    assert error and "аргумент" in text
    assert s.request("ping")["result"] == {}          # сервер жив


def test_check_reports_status_time_and_body():
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            code = 200 if self.path == "/ok" else 503
            body = f"путь {self.path}".encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}/"
    try:
        good = ops.check(base, path="/ok")
        assert good["ok"] and good["status"] == 200 and good["body"] == "путь /ok"
        bad = ops.check(base, path="broken")
        assert not bad["ok"] and bad["status"] == 503
    finally:
        server.shutdown()
    down = ops.check("http://127.0.0.1:9/", timeout=2)
    assert not down["ok"] and down["status"] == 0 and down["error"]


def test_own_engine_tools(session):
    s, state, _tmp = session
    s.request("initialize", {"protocolVersion": "2025-03-26"})
    tools = {t["name"]: t for t in s.request("tools/list")["result"]["tools"]}
    assert {"looma_engine_list", "looma_engine_submit", "looma_engine_share"} <= set(tools)
    # Основной путь — папка, GitHub по желанию: обязательных полей нет.
    assert "required" not in tools["looma_engine_submit"]["inputSchema"]
    assert "directory" in tools["looma_engine_submit"]["inputSchema"]["properties"]
    commit = "c" * 40
    error, text = s.tool("looma_engine_submit", repo="https://github.com/anna/echo",
                         commit=commit)
    assert error and "имя автора" in text
    state.handle = "anna"
    error, made = s.tool("looma_engine_submit", repo="https://github.com/anna/echo",
                         commit=commit, path="engines/echo")
    assert not error and made["ref"] == "anna/echo" and made["submitted"] == 1
    assert made["versions"][0]["status"] == "pending"
    error, listed = s.tool("looma_engine_list")
    assert not error and listed["handle"] == "anna" and listed["engines"][0]["ref"] == "anna/echo"
    error, text = s.tool("looma_engine_share", name="echo", public=True)
    assert error and "нет одобренной версии" in text
    state.layers[0].update(approved=1)
    error, shared = s.tool("looma_engine_share", name="echo", public=True)
    assert not error and shared["public"] is True
    # Модель на своём движке: весов у неё может не быть.
    error, checked = s.tool("looma_model_check", engine="anna/echo")
    assert not error and checked["fits"] and checked["weights"] is None
    error, text = s.tool("looma_model_check")
    assert error and "repo" in text
    error, model = s.tool("looma_model_add", name="parrot", engine="anna/echo",
                          recipe={"repeat": 2})
    assert not error and model["name"] == "anna/parrot" and model["form"] == "движок"


def test_engine_on_own_nodes_nodes_and_calls(session):
    """Агент ведёт автора от папки движка до проверки на своём узле."""
    s, state, tmp = session
    s.request("initialize", {"protocolVersion": "2025-03-26"})
    tools = {t["name"] for t in s.request("tools/list")["result"]["tools"]}
    assert {"looma_engine_try", "looma_node_list", "looma_node_connect", "looma_node_rename",
            "looma_node_disconnect", "looma_call", "looma_job", "looma_income"} <= tools
    instructions = s.request("initialize", {"protocolVersion": "2025-03-26"})["result"]
    assert "skill looma" in instructions["instructions"]
    folder = tmp / "solver"
    folder.mkdir()
    (folder / "looma-engine.yaml").write_text("name: echo\n")
    (folder / "serve.py").write_text("print('ok')\n")
    error, text = s.tool("looma_engine_try", directory=str(folder))
    assert error and "имя автора" in text
    state.handle = "anna"
    error, made = s.tool("looma_engine_try", directory=str(folder))
    assert not error and made["versions"][0]["review"] == "own" and made["files"] == 2
    assert "looma_model_add" in made["next"]
    error, connected = s.tool("looma_node_connect", label="Мастерская")
    assert not error and "--key looma_secretkey1" in connected["command"]
    assert "не повторяй" in connected["note"]
    error, listed = s.tool("looma_node_list")
    assert not error and listed["nodes"][0]["node_id"] == "home-1"
    error, renamed = s.tool("looma_node_rename", node="home-1", title="Стенд")
    assert not error and renamed["title"] == "Стенд"
    error, text = s.tool("looma_node_disconnect", node="home-1", confirm="нет")
    assert error and "confirm" in text
    error, answer = s.tool("looma_call", model="anna/solver", path="/tasks", body={"x": 1})
    assert not error and answer["status"] == 200 and '"path": "/tasks"' in answer["body"]
    error, started = s.tool("looma_call", model="anna/solver", path="/render",
                            **{"async": True})
    assert not error and started["job"]["id"] == "run_1"
    out = tmp / "result.bin"
    error, done = s.tool("looma_job", id="run_1", wait=True, out=str(out))
    assert not error and done["status"] == "succeeded" and out.read_bytes() == b"RESULT"
    error, income = s.tool("looma_income", period="week")
    assert not error and income["payouts"] is False


def test_engine_from_a_folder_to_review_and_reading_code(session, tmp_path):
    """Движок на ревью подаётся папкой, как сервис; код чужого движка читается."""
    s, state, _tmp = session
    s.request("initialize", {"protocolVersion": "2025-03-26"})
    state.handle = "anna"
    folder = tmp_path / "solver"
    (folder / "solver").mkdir(parents=True)
    (folder / "looma-engine.yaml").write_text("name: echo\n")
    (folder / "solver" / "serve.py").write_text("print('ok')\n")
    error, text = s.tool("looma_engine_submit")
    assert error and "directory" in text
    error, text = s.tool("looma_engine_submit", directory=str(folder),
                         repo="https://github.com/anna/echo", commit="c" * 40)
    assert error and "вместе не нужно" in text
    error, made = s.tool("looma_engine_submit", directory=str(folder),
                         origin="https://example.com/anna/echo")
    assert not error and made["submitted"] == 1 and made["files"] == 2
    version = made["versions"][0]
    assert version["status"] == "pending" and version["source"]["upload"]
    assert version["source"]["origin"] == "https://example.com/anna/echo"
    error, code = s.tool("looma_engine_code", engine="bob/solver")
    assert not error and code["number"] == 2 and code["files"][0]["name"] == "solver/serve.py"
    error, file = s.tool("looma_engine_code", engine="bob/solver", file="solver/serve.py")
    assert not error and file["text"].startswith("print")
    error, text = s.tool("looma_engine_code", engine="anna/echo")
    assert error and "нет одобренной версии" in text


def test_agent_turns_a_comfyui_graph_into_a_model(session):
    s, state, tmp = session
    s.request("initialize", {"protocolVersion": "2025-03-26"})
    tools = {t["name"]: t for t in s.request("tools/list")["result"]["tools"]}
    assert "looma_comfy_inspect" in tools and "comfy" in tools["looma_model_add"][
        "inputSchema"]["properties"]
    graph = tmp / "workflow_api.json"
    graph.write_text(json.dumps({"6": {"class_type": "CLIPTextEncode", "inputs": {"text": "x"}},
                                 "7": {"class_type": "CustomFaceDetailer", "inputs": {}}}))
    error, report = s.tool("looma_comfy_inspect", graph=str(graph),
                           write=str(tmp / "m.comfy.yaml"))
    assert not error and report["unknown"] == ["CustomFaceDetailer"]
    assert report["written"].endswith("m.comfy.yaml") and (tmp / "m.comfy.yaml").exists()
    error, checked = s.tool("looma_model_check", comfy=str(tmp / "m.comfy.yaml"))
    assert not error and checked["engine"] == "comfyui" and checked["fits"] is True
    error, made = s.tool("looma_model_add", name="fox", comfy=str(tmp / "m.comfy.yaml"),
                         handle="anna")
    assert not error and made["name"] == "anna/fox"
    assert state.entries[-1]["recipe"]["engine"] == "comfyui"
    error, _changed = s.tool("looma_model_set", name="fox", comfy=str(tmp / "m.comfy.yaml"))
    assert not error and state.regraphs
    error, sets = s.tool("looma_comfy_sets")
    assert not error and sets["extensions"][0]["ref"] == "looma-sets/kjnodes"


def test_agent_runs_a_comfyui_graph_without_a_model(session, monkeypatch):
    """Агент прогоняет граф на площадке до того, как заводить модель."""
    s, state, tmp = session
    monkeypatch.setattr("loomafloat.client.time.sleep", lambda sec: None)
    s.request("initialize", {"protocolVersion": "2025-03-26"})
    tools = {t["name"] for t in s.request("tools/list")["result"]["tools"]}
    assert {"looma_comfy_run", "looma_comfy_runs"} <= tools
    graph = tmp / "workflow_api.json"
    graph.write_text(json.dumps({
        "4": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": "sdxl.safetensors"}},
        "12": {"class_type": "LoadImage", "inputs": {"image": "cat.png"}}}))
    (tmp / "photo.png").write_bytes(b"\x89PNG photo")
    described = tmp / "m.comfy.yaml"
    described.write_text("graph: workflow_api.json\nweights:\n  - {folder: checkpoints, "
                         "repo: stabilityai/sdxl, file: sdxl.safetensors}\n")
    error, text = s.tool("looma_comfy_run", graph=str(graph))
    assert error and "weights" in text
    error, done = s.tool("looma_comfy_run", graph=str(graph), weights=str(described),
                         files={"cat.png": str(tmp / "photo.png")}, out=str(tmp / "out"))
    assert not error and done["status"] == "succeeded" and done["files_sent"] == ["cat.png"]
    assert len(done["saved"]) == 2 and (tmp / "out" / "0_9_ComfyUI_0.png").exists()
    assert done["ui"] == {"14": {"text": ["готово"]}}
    error, queued = s.tool("looma_run", engine="looma/comfyui", graph=str(described),
                           wait=False, files={"cat.png": str(tmp / "photo.png")})
    assert not error and queued["status"] == "queued" and queued["id"].startswith("cmp_")
    error, listed = s.tool("looma_comfy_runs")
    assert not error and len(listed["runs"]) == 2
    error, cancelled = s.tool("looma_comfy_runs", id=queued["id"], cancel=True)
    assert not error and cancelled["status"] == "cancelled"


def test_agent_opens_the_editor_for_a_person(session, monkeypatch):
    """Ревью 6.1: у агента есть инструмент, который открывает редактор ComfyUI."""
    s, _state, _tmp = session
    opened = []
    monkeypatch.setattr("webbrowser.open", lambda url: opened.append(url) or True)
    s.request("initialize", {"protocolVersion": "2025-03-26"})
    assert "looma_comfy_editor" in {t["name"] for t in s.request("tools/list")["result"]["tools"]}
    error, made = s.tool("looma_comfy_editor", open=False)
    assert not error and made["url"] == "https://comfyui.apps.example.ru/" and not made["opened"]
    assert "согласие" in made["how"] and opened == []


def test_agent_fills_editor_weights_and_runs_without_listing_them(session, monkeypatch):
    """Агент кладёт файл в веса редактора, и прогон без весов его находит."""
    s, state, tmp = session
    monkeypatch.setattr("loomafloat.client.time.sleep", lambda sec: None)
    s.request("initialize", {"protocolVersion": "2025-03-26"})
    assert "looma_comfy_weights" in {t["name"] for t in s.request("tools/list")["result"]["tools"]}
    error, text = s.tool("looma_comfy_weights", action="add", ref="stabilityai/sdxl/sdxl.safetensors")
    assert error and "folder" in text
    error, made = s.tool("looma_comfy_weights", action="add", ref="stabilityai/sdxl/sdxl.safetensors",
                         folder="checkpoints")
    assert not error and made["name"] == "stabilityai/sdxl/sdxl.safetensors"
    error, listed = s.tool("looma_comfy_weights")
    assert not error and [w["name"] for w in listed["mine"]] == ["stabilityai/sdxl/sdxl.safetensors"]
    assert listed["platform"][0]["models"] == ["comfy-sdxl"]
    graph = tmp / "workflow_api.json"
    graph.write_text(json.dumps({"4": {"class_type": "CheckpointLoaderSimple",
                                       "inputs": {"ckpt_name": "sdxl.safetensors"}}}))
    error, done = s.tool("looma_comfy_run", graph=str(graph), out=str(tmp / "out"))
    assert not error and done["status"] == "succeeded"
    assert "weights" not in state.run_requests[-1], "веса не названы: их берёт площадка"
    error, gone = s.tool("looma_comfy_weights", action="remove", ref="stabilityai/sdxl/sdxl.safetensors")
    assert not error and gone["removed"] is True


def test_agent_makes_a_weights_record_and_a_model_from_it(session):
    """Агент ищет модель по адресу весов, заводит запись и модель по ней (шаг 4)."""
    s, state, _tmp = session
    state.handle = "anna"
    state.models = [{"id": "Qwen/Qwen3-8B", "kind": "text", "status": "cold",
                     "aliases": ["qwen-8b"], "weights": "Qwen/Qwen3-8B"}]
    s.request("initialize", {"protocolVersion": "2025-03-26"})
    names = {t["name"] for t in s.request("tools/list")["result"]["tools"]}
    assert {"looma_weights", "looma_hf"} <= names
    error, found = s.tool("looma_models", query="qwen-8b")
    assert not error and [m["id"] for m in found] == ["Qwen/Qwen3-8B"]
    error, none = s.tool("looma_models", query="anna/qwen-legal")
    assert not error and none["models"] == [] and "looma_model_add" in none["hint"]
    error, made = s.tool("looma_weights", action="add", ref="anna/qwen-legal", summary="Юр")
    assert not error and made["ref"] == "anna/qwen-legal" and made["new_version"]
    assert made["address"] and not made["existed"]
    error, listed = s.tool("looma_weights")
    assert not error and "anna/qwen-legal" in [w["ref"] for w in listed["open"]]
    error, _model = s.tool("looma_model_add", weights="anna/qwen-legal")
    assert not error
    sent = [c for c in state.calls if c[0] == "POST" and c[1] == "/api/services"]
    assert json.loads(sent[-1][3])["weights"] == "anna/qwen-legal"
    error, accounts = s.tool("looma_hf")
    assert not error and accounts["accounts"] == []
    error, login = s.tool("looma_hf", action="login")
    assert not error and login["login_url"].endswith("/api/auth/huggingface/start")
    state.hf = {"anna"}
    error, gone = s.tool("looma_hf", action="forget", name="anna")
    assert not error and gone["removed"]


def test_agent_copies_an_open_recipe_and_calls_it_by_name(session):
    """Агент копирует открытый рецепт к автору: копию зовут по имени, моделью её
    не делают."""
    s, state, _tmp = session
    state.handle = "anna"
    s.request("initialize", {"protocolVersion": "2025-03-26"})
    assert "looma_recipe" in {t["name"] for t in s.request("tools/list")["result"]["tools"]}
    error, listed = s.tool("looma_recipe")
    assert not error and [r["ref"] for r in listed["open"]] == ["bob/tone"]
    error, copied = s.tool("looma_recipe", action="copy", ref="bob/tone")
    assert not error and copied["based_on"]["ref"] == "bob/tone"
    error, text = s.tool("looma_recipe", action="model", ref="tone")
    assert error and "name" in text
    assert copied["call"]["callable"] and copied["call"]["label"] == "anna/tone"
    error, text = s.tool("looma_recipe", action="model", ref="tone", name="tone-bot")
    assert error and "зовут по имени anna/tone" in text
    error, made = s.tool("looma_recipe", action="add", name="loud", base="chat-model",
                         preset={"system": "Громко"})
    assert not error and made["ref"] == "anna/loud"
    error, text = s.tool("looma_model_add", name="loud-bot", from_recipe="loud")
    assert error and "зовут по имени anna/loud" in text


def test_agent_tries_a_recipe_as_a_draft(session, monkeypatch):
    """Агент пробует рецепт черновиком вместо прогона: try заводит версию и зовёт её."""
    s, state, tmp = session
    state.handle = "anna"
    monkeypatch.setattr("loomafloat.client.time.sleep", lambda sec: None)
    s.request("initialize", {"protocolVersion": "2025-03-26"})
    tools = {t["name"]: t for t in s.request("tools/list")["result"]["tools"]}
    assert "try" in tools["looma_recipe"]["inputSchema"]["properties"]["action"]["enum"]
    error, tried = s.tool("looma_recipe", action="try", name="loud", engine="bob/echo",
                          fields={"tone": "loud"}, input={"text": "привет"})
    assert not error, tried
    assert tried["draft"] == "anna/loud@1" and tried["job"]["status"] == "succeeded"
    assert "ПРИВЕТ" in tried["body"]
    error, again = s.tool("looma_call", model="anna/loud@1", input={"text": "x"})
    assert not error and again["job"]["detail"]["recipe_ref"] == "anna/loud@1"
    error, made = s.tool("looma_recipe", action="add", name="tone", base="chat-model",
                         preset={"system": "Громко"})
    error, answer = s.tool("looma_call", model="anna/tone@1", text="привет")
    assert not error and answer["model"] == "anna/tone@1"


def test_agent_runs_a_recipe_once_before_making_a_model(session, monkeypatch):
    """Агент прогоняет рецепт на движке и получает ответ движка."""
    s, state, _tmp = session
    monkeypatch.setattr("loomafloat.client.time.sleep", lambda sec: None)
    s.request("initialize", {"protocolVersion": "2025-03-26"})
    assert "looma_run" in {t["name"] for t in s.request("tools/list")["result"]["tools"]}
    error, done = s.tool("looma_run", engine="bob/echo", recipe={"tone": "loud"},
                         inputs={"text": "привет"})
    assert not error and done["status"] == "succeeded" and done["content"] == {"output": "ПРИВЕТ"}
    assert state.computes["cmp_1"]["body"]["recipe"] == {"tone": "loud"}
    error, queued = s.tool("looma_run", engine="bob/echo", recipe={}, wait=False)
    assert not error and queued["id"] == "cmp_2"
    error, listed = s.tool("looma_run")
    assert not error and len(listed["runs"]) == 2


def test_agent_lists_and_revokes_service_accesses(session):
    """Агент человека видит доступы сервисов и отзывает по его слову."""
    s, state, _tmp = session
    s.request("initialize", {"protocolVersion": "2025-03-26"})
    tools = {t["name"]: t for t in s.request("tools/list")["result"]["tools"]}
    assert "только по слову человека" in tools["looma_access"]["description"]
    error, listed = s.tool("looma_access")
    assert not error and [c["slug"] for c in listed["data"]] == ["curator"]
    error, text = s.tool("looma_access", action="revoke")
    assert error and "id" in text
    error, gone = s.tool("looma_access", action="revoke", id=7)
    assert not error and gone == {"revoked": 7}


def test_agent_picks_a_build_only_when_needed_and_checks_it(session):
    """Шаг 5: агент видит сборки модели, присоединяет сборку и проверяет её
    закреплённым пробным вызовом."""
    s, state, _tmp = session
    state.models = [{"id": "Qwen/Qwen3-8B", "kind": "text", "status": "ready",
                     "builds": ["looma/torch", "looma/vllm"]}]
    s.request("initialize", {"protocolVersion": "2025-03-26"})
    tools = {t["name"]: t for t in s.request("tools/list")["result"]["tools"]}
    assert "только когда сервису нужно поведение" in tools["looma_build"]["description"]
    assert "build" in tools["looma_call"]["inputSchema"]["properties"]
    error, found = s.tool("looma_models", query="Qwen/Qwen3-8B")
    assert not error and found[0]["builds"] == ["looma/torch", "looma/vllm"]
    error, of_model = s.tool("looma_build", model="Qwen/Qwen3-8B")
    assert not error and of_model["builds"] == ["looma/torch", "looma/vllm"]
    error, listed = s.tool("looma_build")
    assert not error and {b["ref"] for b in listed["builds"]} >= {"looma/vllm", "bob/v100"}
    error, made = s.tool("looma_build", action="attach", model="Qwen/Qwen3-8B",
                         build="bob/v100")
    assert not error and "build=bob/v100" in made["next"]
    error, answer = s.tool("looma_call", model="Qwen/Qwen3-8B", text="привет", build="bob/v100")
    assert not error and answer["build"] == "bob/v100" and "эхо: привет" in answer["answer"]
    assert state.chats[-1]["build"] == "bob/v100"
    error, message = s.tool("looma_build", action="add", ref="kj", engine="looma/comfyui")
    assert error and "движок без расширений уже сборка" in message
