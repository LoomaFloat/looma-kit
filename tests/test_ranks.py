"""Движок с топологией у себя: `looma engine run`, канал вместо агента и образцы
`ring` и `layers` без видеокарты."""

from __future__ import annotations

import builtins
import importlib.util
import json
import sys
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from loomafloat import cli, ranks

ENGINES = Path(__file__).resolve().parent.parent / "engines"


def _post(url, body, headers=None, timeout=10):
    request = urllib.request.Request(url, data=body, method="POST", headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as answer:
            return answer.status, answer.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


@pytest.fixture(params=["yaml", "plain"])
def reader(request, monkeypatch):
    """Манифест читается и с PyYAML, и без него: kit без зависимостей."""
    if request.param == "plain":
        real = builtins.__import__

        def no_yaml(name, *args, **kwargs):
            if name == "yaml":
                raise ImportError(name)
            return real(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", no_yaml)
    elif importlib.util.find_spec("yaml") is None:
        pytest.skip("PyYAML не установлен")
    return ranks.read_manifest


def test_манифесты_образцов_читаются_с_топологией(reader):
    ring = reader(ENGINES / "ring")
    assert ring == {"name": "ring", "kinds": ["text"],
                    "command": ["python", "-m", "ring_engine.server"],
                    "ranks": (2, 2), "cards": 1,
                    "environment": {"kind": "python", "declared": False},
                    "device": ["cuda", "mps", "cpu"]}
    layers = reader(ENGINES / "layers")
    assert layers["ranks"] == (2, 4) and layers["command"][-1] == "layers_engine.server"
    assert reader(ENGINES / "echo")["ranks"] == (1, 1)
    assert reader(ENGINES / "echo-box")["environment"]["dockerfile"] == "Dockerfile"


def test_команда_списком_строк_без_yaml(tmp_path, reader):
    (tmp_path / "looma-engine.yaml").write_text(
        "name: x\ncommand:\n  - python\n  - -m\n  - x.server   # вход\n"
        "topology:\n  cards: 1\n  ranks: 3\n")
    assert reader(tmp_path) == {"name": "x", "kinds": ["api"],
                                "command": ["python", "-m", "x.server"],
                                "ranks": (3, 3), "cards": 1,
                                "environment": {"kind": "python", "declared": False},
                                "device": ["cuda"]}


@pytest.mark.parametrize("block, expected", [
    ("topology:\n  ranks:\n    min: 2\n    max: 4\n  cards: 2\n", ((2, 4), 2)),
    ("topology: {ranks: 2, cards: 1}\n", ((2, 2), 1)),
    ("topology: {ranks: {min: 2, max: 3}, weights: split}\n", ((2, 3), 1)),
    ("topology:\n  ranks: {min: 2, max: 4}   # диапазон\n  weights: split\n", ((2, 4), 1)),
])
def test_топология_любой_записью_yaml(tmp_path, reader, block, expected):
    """Блоком, одной строкой и строками `min:`/`max:`: оркестратор принимает
    все эти записи, и `looma engine run` без PyYAML их тоже читает."""
    (tmp_path / "looma-engine.yaml").write_text("name: x\ncommand: [python, x.py]\n" + block +
                                                "weights: hf\n")
    found = reader(tmp_path)
    assert (found["ranks"], found["cards"]) == expected


def test_рангов_не_прочитать_просим_число(tmp_path, reader):
    (tmp_path / "looma-engine.yaml").write_text(
        "name: x\ncommand: [python, x.py]\ntopology:\n  ranks: &n 2\n")
    found = reader(tmp_path)
    if found["ranks"] is None:
        with pytest.raises(ranks.RanksError, match="--ranks N"):
            ranks.choose_ranks(found["ranks"], None)
        assert ranks.choose_ranks(found["ranks"], 2) == 2


def test_число_рангов_в_пределах_объявленного():
    assert ranks.choose_ranks((2, 4), None) == 2
    assert ranks.choose_ranks((2, 4), 3) == 3
    with pytest.raises(ranks.RanksError, match="от 2 до 4 рангов"):
        ranks.choose_ranks((2, 4), 5)
    with pytest.raises(ranks.RanksError, match="рангов 2"):
        ranks.choose_ranks((2, 2), 1)


def test_python_команды_называет_автор():
    assert ranks.python_command(["python", "-m", "a"], "/venv/bin/python") == \
        ["/venv/bin/python", "-m", "a"]
    assert ranks.python_command(["./serve", "--x"], "/venv/bin/python") == ["./serve", "--x"]


class _Inbox(BaseHTTPRequestHandler):
    got: list = []

    def log_message(self, *_args):
        pass

    def do_POST(self):                            # noqa: N802
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.got.append((self.server.server_port, self.path,
                         self.headers.get("X-Looma-From-Rank"), body))
        self.send_response(202)
        self.send_header("Content-Length", "0")
        self.end_headers()


def test_канал_доставляет_как_агент():
    """202 сразу, тело в /looma/message получателя с номером отправителя;
    отрицательный номер: всем, кроме отправителя; чужая задача и нет ранга: отказ."""
    _Inbox.got = []
    servers = [ThreadingHTTPServer(("127.0.0.1", 0), _Inbox) for _ in range(3)]
    for server in servers:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    ports = {rank: s.server_port for rank, s in enumerate(servers)}
    channel = ranks.Channel("g1", ports)
    channel.start()
    try:
        send = channel.url + "/send"
        assert _post(send, b"hi", {"X-Looma-Task": "g1-r0", "X-Looma-To-Rank": "2"})[0] == 202
        assert _post(send, b"all", {"X-Looma-Task": "g1-r1", "X-Looma-To-Rank": "-1"})[0] == 202
        assert _post(send, b"x", {"X-Looma-Task": "other-r0", "X-Looma-To-Rank": "1"})[0] == 502
        assert _post(send, b"x", {"X-Looma-Task": "g1-r0", "X-Looma-To-Rank": "7"})[0] == 502
        assert _post(send, b"x", {"X-Looma-Task": "g1-r0"})[0] == 400
        for _ in range(100):
            if len(_Inbox.got) >= 3:
                break
            threading.Event().wait(0.05)
        got = sorted(_Inbox.got)
        assert (ports[2], "/looma/message", "0", b"hi") in got
        assert {(p, b) for p, _path, frm, b in got if frm == "1"} == \
            {(ports[0], b"all"), (ports[2], b"all")}
    finally:
        channel.stop()
        for server in servers:
            server.shutdown()


def test_ready_и_forward_как_у_агента():
    channel = ranks.Channel("g1", {0: 1, 1: 2})
    channel.start()
    try:
        task = {"X-Looma-Task": "g1-r0", "Content-Type": "application/json"}
        assert _post(channel.url + "/ready", b'{"port": 9000}', task)[0] == 200
        assert _post(channel.url + "/ready", b"{}", task)[0] == 400
        status, body = _post(channel.url + "/forward",
                             b'{"ports": {"0": [29500], "1": [29501]},'
                             b'"hosts": {"0": "127.0.0.10", "1": "127.0.0.11"}}', task)
        assert status == 200 and json.loads(body) == {"listening": 0, "ranks": []}
        for bad in (b'{"ports": [29500]}', b'{"ports": {"0": [1]}}',
                    b'{"external": [42], "hosts": {"0":"0.0.0.0"}}',
                    b'{"external": [true], "hosts": {"0":"127.0.0.1"}}',
                    b'{"external": [42,42], "hosts": {"0":"127.0.0.1"}}'):
            assert _post(channel.url + "/forward", bad, task)[0] == 502
        assert _post(channel.url + "/forward", b"{}", task)[0] == 502
        assert _post(channel.url + "/forward", b"no", task)[0] == 400
        other = {"X-Looma-Task": "other-r0"}
        assert _post(channel.url + "/forward", b'{"ports": {"0": [1]}}', other)[0] == 502
    finally:
        channel.stop()


class _Slow(BaseHTTPRequestHandler):
    """Получатель, который отвечает не сразу: следующее сообщение агент
    везёт только после ответа на прошлое."""
    order: list = []
    inside = 0

    def log_message(self, *_args):
        pass

    def do_POST(self):                            # noqa: N802
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        _Slow.inside += 1
        _Slow.order.append((body, _Slow.inside))
        threading.Event().wait(0.2)
        _Slow.inside -= 1
        self.send_response(202)
        self.send_header("Content-Length", "0")
        self.end_headers()


def test_сообщения_рангу_едут_по_одному():
    _Slow.order, _Slow.inside = [], 0
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Slow)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    channel = ranks.Channel("g1", {0: 1, 1: server.server_port})
    channel.start()
    try:
        for body in (b"1", b"2", b"3"):
            assert _post(channel.url + "/send", body,
                         {"X-Looma-Task": "g1-r0", "X-Looma-To-Rank": "1"})[0] == 202
        for _ in range(100):
            if len(_Slow.order) >= 3:
                break
            threading.Event().wait(0.05)
        assert _Slow.order == [(b"1", 1), (b"2", 1), (b"3", 1)], "по порядку, не разом"
    finally:
        channel.stop()
        server.shutdown()


def test_карты_рангов_как_на_площадке(monkeypatch):
    monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)
    smi = type("R", (), {"stdout": "0\n1\n2\n3\n"})
    cards, note = ranks.local_cards(2, 2, which=lambda _n: "/usr/bin/nvidia-smi",
                                    run=lambda *a, **k: smi)
    assert cards == {0: ["0", "1"], 1: ["2", "3"]} and not note
    cards, note = ranks.local_cards(3, 2, which=lambda _n: "/usr/bin/nvidia-smi",
                                    run=lambda *a, **k: smi)
    assert cards == {} and "рангам нужно 6" in note
    assert ranks.local_cards(2, 1, which=lambda _n: None) == ({}, "")
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "0")
    assert ranks.local_cards(2, 1, which=lambda _n: "/x", run=lambda *a, **k: smi) == ({}, "")


class _Health(BaseHTTPRequestHandler):
    body = b'{"ready": true}'

    def log_message(self, *_args):
        pass

    def do_GET(self):                             # noqa: N802
        self.send_response(200)
        self.send_header("Content-Length", str(len(self.body)))
        self.end_headers()
        self.wfile.write(self.body)


def test_здоровье_без_status_ok_не_готовность(tmp_path):
    """Площадка считает реплику готовой по 200 и `{"status": "ok"}`; у себя так же."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Health)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        group = ranks.Ranks(tmp_path, count=1, command=["x"], port=server.server_port)
        assert group.health() is None
        with pytest.raises(ranks.RanksError, match='status'):
            group.wait_ready(1)
        _Health.body = b'{"status": "ok"}'
        assert group.health() == {"status": "ok"}
    finally:
        _Health.body = b'{"ready": true}'
        server.shutdown()


def test_кольцо_на_двух_рангах_у_себя():
    """Образец `ring` целиком: два процесса, канал, ответ ранга 0 после круга."""
    seen = {}

    def call(group):
        status, body = _post(f"http://127.0.0.1:{group.ports[0]}/v1/chat/completions",
                             json.dumps({"messages": [{"role": "user", "content": "привет"}]})
                             .encode(), {"Content-Type": "application/json"}, timeout=40)
        seen.update(status=status, body=json.loads(body), sent=group.channel.sent)
        return True

    lines = []
    code = ranks.run(ENGINES / "ring", ranks=None, port=ranks.free_port(), python=sys.executable,
                     say=lines.append, ready_timeout=30, until=call)
    assert code == 0
    assert seen["status"] == 200, seen
    assert seen["body"]["choices"][0]["message"]["content"] == "привет (круг: 0 → 1 → 0)"
    assert seen["sent"] >= 4, "знакомство с рангом 0 (hello, welcome) и два шага круга"
    assert any("рангов 2" in line for line in lines)
    assert any(line.startswith("[ранг 1]") for line in lines)


def test_завершение_ранга_словами():
    assert ranks._ended(3) == "завершился с кодом 3"
    assert ranks._ended(-15) == "остановлен сигналом 15"
    assert "не хватает памяти" in ranks._ended(-9)


def test_упавший_ранг_называется(tmp_path):
    (tmp_path / "looma-engine.yaml").write_text(
        "name: fall\ncommand: [python, fall.py]\ntopology:\n  ranks: 2\n")
    (tmp_path / "fall.py").write_text(
        "import os, sys, time\n"
        "from http.server import HTTPServer, BaseHTTPRequestHandler\n"
        "if os.environ['LOOMA_RANK'] == '1':\n"
        "    print('ранг 1 падает'); sys.exit(3)\n"
        "time.sleep(60)\n")
    lines = []
    with pytest.raises(ranks.RanksError, match="ранг 1 завершился с кодом 3"):
        ranks.run(tmp_path, ranks=None, port=ranks.free_port(), python=sys.executable,
                  say=lines.append, ready_timeout=20)
    assert "[ранг 1] ранг 1 падает" in lines


def test_переменные_договора_у_каждого_ранга(tmp_path):
    group = ranks.Ranks(tmp_path, count=3, command=["true"], port=18000,
                        env={"LOOMA_MODEL": "org/model"})
    env = group.env_of(2)
    assert env["LOOMA_RANK"] == "2" and env["LOOMA_GROUP_SIZE"] == "3"
    assert env["LOOMA_TASK_ID"] == f"{group.group}-r2"
    assert env["LOOMA_SERVE_PORT"] == str(group.ports[2]) and group.ports[0] == 18000
    assert env["LOOMA_AGENT_URL"].startswith("http://127.0.0.1:")
    assert env["LOOMA_MODEL"] == "org/model"
    assert group.channel.rank_of(env["LOOMA_TASK_ID"]) == 2


def test_cli_engine_run_отказы(capsys, tmp_path):
    code = cli.main(["engine", "run", str(ENGINES / "ring"), "--ranks", "5"])
    assert code == 1 and "движок объявил рангов 2" in capsys.readouterr().err
    code = cli.main(["engine", "run", str(tmp_path)])
    assert code == 1 and "нет looma-engine.yaml" in capsys.readouterr().err
    (tmp_path / "looma-engine.yaml").write_text("name: bad\nimage: {}\n")
    code = cli.main(["engine", "run", str(tmp_path)])
    assert code == 1 and "environment.image" in capsys.readouterr().err


def test_ранг_0_кольца_готов_когда_отозвались_остальные(monkeypatch):
    """Запущен не значит слушает: ранг 0 говорит «ok», когда ранг 1 сообщил о
    себе, и отвечает ему, чтобы тот больше не сообщал."""
    monkeypatch.setenv("LOOMA_RANK", "0")
    monkeypatch.setenv("LOOMA_GROUP_SIZE", "2")
    spec = importlib.util.spec_from_file_location(
        "ring_server_under_test", ENGINES / "ring" / "ring_engine" / "server.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    sent = []
    monkeypatch.setattr(module, "send", lambda rank, message: sent.append((rank, message)))
    assert not module.ready()
    module.received({"hello": 1})
    assert module.ready() and sent == [(1, {"welcome": True})]


# ------------------------------------------------------------ образец layers
@pytest.fixture
def layers(monkeypatch):
    """Служба ранга 0 образца `layers` без torch: договор HTTP и сборка реплики."""
    monkeypatch.setenv("LOOMA_RANK", "0")
    monkeypatch.setenv("LOOMA_GROUP_SIZE", "3")
    spec = importlib.util.spec_from_file_location(
        "layers_engine_server_under_test", ENGINES / "layers" / "layers_engine" / "server.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), module.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    threading.Thread(target=module.work, daemon=True).start()
    module.base = f"http://127.0.0.1:{httpd.server_address[1]}"
    yield module
    httpd.shutdown()
    sys.modules.pop(spec.name, None)


def test_слои_делятся_между_рангами_без_пропусков():
    spec = importlib.util.spec_from_file_location(
        "layers_bounds", ENGINES / "layers" / "layers_engine" / "server.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert [module.bounds(28, 2, r) for r in range(2)] == [(0, 14), (14, 28)]
    assert [module.bounds(28, 3, r) for r in range(3)] == [(0, 9), (9, 18), (18, 28)]
    for layers in range(4, 40):
        for size in range(2, 5):
            parts = [module.bounds(layers, size, r) for r in range(size)]
            assert parts[0][0] == 0 and parts[-1][1] == layers
            assert all(a[1] == b[0] and a[0] < a[1] for a, b in zip(parts, parts[1:]))


def test_ранг_0_готов_когда_собраны_все_ранги(layers):
    def health():
        request = urllib.request.Request(layers.base + "/health")
        try:
            with urllib.request.urlopen(request, timeout=5) as answer:
                return answer.status, json.loads(answer.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    assert health()[0] == 503
    layers.STATE.update(ready=True, layers="0–8 из 28")
    status, body = health()
    assert status == 503 and body["stage"] == "жду ранги 1, 2"
    status, _ = _post(layers.base + "/v1/chat/completions",
                      json.dumps({"messages": [{"role": "user", "content": "x"}]}).encode())
    assert status == 503
    for rank in (1, 2):
        message = json.dumps({"kind": "ready", "rank": rank}).encode() + b"\n"
        assert _post(layers.base + "/looma/message", message,
                     {"X-Looma-From-Rank": str(rank)})[0] == 202
    for _ in range(100):
        if health()[0] == 200:
            break
        threading.Event().wait(0.05)
    status, body = health()
    assert status == 200 and body["ranks"] == 3 and body["layers"] == "0–8 из 28"


def test_токен_последнего_ранга_будит_свой_шаг(layers):
    waiting = {"done": threading.Event(), "answer": None}
    layers.WAITING[("job", 4)] = waiting
    layers.handle(2, {"kind": "token", "job": "job", "step": 3, "token": 1}, None)
    assert not waiting["done"].is_set()
    layers.handle(2, {"kind": "token", "job": "job", "step": 4, "token": 77}, None)
    assert waiting["done"].is_set() and waiting["answer"]["token"] == 77


# ------------------------------------------------------------ вывод топологии
from loomafloat import ops  # noqa: E402

import fake_api  # noqa: E402


def test_топология_строкой():
    assert ops.topology_text(None) == ""
    assert ops.topology_text({"ranks": {"min": 1, "max": 1}, "cards": 1}) == ""
    assert ops.topology_text({"ranks": {"min": 2, "max": 2}, "cards": 1}) == \
        "рангов 2, по карте на ранг"
    assert ops.topology_text({"ranks": {"min": 2, "max": 4}, "cards": 1, "weights": "split"}) \
        == "рангов от 2 до 4, по карте на ранг, веса делятся между рангами"
    assert ops.topology_text({"ranks": 3, "cards": 2, "weights": "whole"}) == \
        "рангов 3, по 2 карты на ранг, веса целиком на каждом ранге"
    assert ops.topology_text({"ranks": {"min": 1, "max": 1}, "cards": 5}) == \
        "рангов 1, по 5 карт на ранг"


def test_ранги_проверки_строками():
    lines = ops.ranks_lines({
        "chosen": None, "why": "рангов 2: при 2 не встают все ранги", "need_gib": 22.0,
        "weights_gib": 40.0,
        "rows": [{"rank": 0, "fits": True, "cards": 1}, {"rank": 1, "fits": False,
                                                        "why": "встаёт рангов 1 из 2"}],
        "notes": ["размер весов не известен"]})
    assert lines == ["  рангов 2: при 2 не встают все ранги",
                     "  на карту ранга нужно 22.0 ГиБ (веса 40.0 ГиБ на всю реплику)",
                     "  ранг 0: встаёт, карт 1", "  ранг 1: не встаёт: встаёт рангов 1 из 2",
                     "  размер весов не известен"]
    assert ops.ranks_lines({"rows": [{"rank": 0, "fits": True, "cards": 0}]}) == \
        ["  ранг 0: встаёт, на процессоре"]


def test_версия_движка_и_сборка_показывают_топологию():
    shape = {"ranks": {"min": 2, "max": 4}, "cards": 1, "weights": "split"}
    lines = ops.layer_lines({"ref": "anna/layers", "kind": "engine", "versions": [
        {"number": 2, "status": "approved", "source": {"upload": "x"}, "topology": shape},
        {"number": 1, "status": "approved", "source": {"upload": "y"},
         "topology": {"ranks": {"min": 1, "max": 1}, "cards": 1}}]})
    assert "    топология: рангов от 2 до 4, по карте на ранг, веса делятся между рангами" \
        in lines
    assert sum("топология" in line for line in lines) == 1
    row = {"ref": "anna/layers", "author": "anna", "kind": "engine", "topology": shape}
    assert "рангов от 2 до 4" in ops.build_line(row)
    assert any(line.startswith("  топология: рангов от 2 до 4") and "ранг 0" in line
               for line in ops.build_lines(row))
    assert "топология" not in ops.build_line({"ref": "looma/vllm", "platform": True})


def test_модель_на_движке_с_топологией_показывает_её():
    entry = {"id": 1, "label": "anna/pipe", "status": "running", "min_replicas": 0,
             "max_replicas": 2, "replicas": [], "launch_spec": {"engine": "anna/layers",
                                                          "engine_version": 2},
             "topology": {"ranks": {"min": 2, "max": 4}, "cards": 1, "weights": "split"}}
    lines = cli._model_lines(entry)
    assert any(line.startswith("  топология движка: рангов от 2 до 4") for line in lines)
    assert ops.entry_row(entry)["topology"]["cards"] == 1
    plain = dict(entry, topology=None)
    assert "topology" not in ops.entry_row(plain)
    assert not any("топология" in line for line in cli._model_lines(plain))


@pytest.fixture
def api(tmp_path, monkeypatch):
    server, state = fake_api.start()
    base = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setenv("LOOMA_CONFIG", str(tmp_path / "config.json"))
    for name in ("LOOMA_API_KEY", "LOOMA_APP_TOKEN", "LOOMA_API_URL"):
        monkeypatch.delenv(name, raising=False)
    assert cli.main(["--api", base, "login", "--key", fake_api.KEY]) == 0
    yield base, state
    server.shutdown()


def test_cli_try_движка_с_топологией_ведёт_на_свои_узлы(api, capsys):
    _base, state = api
    state.handle = "anna"
    capsys.readouterr()
    assert cli.main(["engine", "try", str(ENGINES / "ring")]) == 0
    out = capsys.readouterr().out
    assert "топология: рангов от 2 до 4" in out
    assert "looma model check --engine anna/echo --own" in out
    assert "looma model add <имя> --engine anna/echo --own" in out
    assert f"looma engine run {ENGINES / 'ring'}" in out
    assert cli.main(["engine", "try", str(ENGINES / "echo")]) == 0
    out = capsys.readouterr().out
    assert "--own`" not in out and "looma model add <имя> --engine anna/echo`" in out


def test_cli_проверка_модели_на_своих_узлах_с_рангами(api, capsys):
    _base, state = api
    state.check_ranks = {"chosen": 2, "min": 2, "max": 4, "cards": 1, "weights": "split",
                         "need_gib": 1.5, "weights_gib": 1.1,
                         "why": "рангов 2: наименьшее из 2–4, при котором встают все ранги",
                         "rows": [{"rank": 0, "fits": True, "cards": 1},
                                  {"rank": 1, "fits": True, "cards": 1}], "notes": []}
    capsys.readouterr()
    assert cli.main(["model", "check", "--engine", "anna/layers", "--repo", "Qwen/Qwen3-0.6B",
                     "--own"]) == 0
    out = capsys.readouterr().out
    assert state.model_checks[-1]["contours"] == ["own"]
    assert "движок anna/layers: рангов от 2 до 4, по карте на ранг, веса делятся" in out
    assert "модель встанет на ваших узлах: реплика из рангов (2)" in out
    assert "  рангов 2: наименьшее из 2–4" in out and "  ранг 1: встаёт, карт 1" in out
    state.check_ranks = {"chosen": None, "min": 2, "max": 4, "cards": 1, "need_gib": 30.0,
                         "why": "рангов 4: при 4 не встают все ранги",
                         "rows": [{"rank": 0, "fits": False, "why": "нет карты с 30 ГиБ"}],
                         "notes": []}
    assert cli.main(["model", "check", "--engine", "anna/layers", "--node", "home-1"]) == 0
    out = capsys.readouterr().out
    assert state.model_checks[-1]["own_node"] == "home-1"
    assert "сейчас ранги на вашем узле home-1 не встают" in out
    assert "ранг 0: не встаёт: нет карты с 30 ГиБ" in out


def test_mcp_ведёт_движок_с_топологией(tmp_path):
    from test_mcp import Session

    server, state = fake_api.start()
    s = Session(f"http://127.0.0.1:{server.server_port}", tmp_path)
    try:
        init = s.request("initialize", {"protocolVersion": "2025-03-26"})["result"]
        assert "looma engine run" in init["instructions"]
        tools = {t["name"]: t for t in s.request("tools/list")["result"]["tools"]}
        assert {"own_nodes", "node"} <= set(tools["looma_model_check"]["inputSchema"]
                                            ["properties"])
        state.handle = "anna"
        error, made = s.tool("looma_engine_try", directory=str(ENGINES / "ring"))
        assert not error and made["topology"]["ranks"] == {"min": 2, "max": 4}
        assert "own_nodes" in made["next"] and "looma engine run" in made["next"]
        state.check_ranks = {"chosen": 3, "why": "рангов 3", "rows": [], "notes": []}
        error, found = s.tool("looma_model_check", engine="anna/echo", own_nodes=True)
        assert not error and found["stages"] == 3 and found["ranks"]["why"] == "рангов 3"
        assert found["topology_text"].startswith("рангов от 2 до 4")
        assert state.model_checks[-1]["contours"] == ["own"]
    finally:
        s.close()
        server.shutdown()


def test_версия_движка_без_памяти_машины_показывает_подсказку():
    note = ("Объявите requires.ram_gib в looma-engine.yaml, иначе движок держит долю памяти "
            "машины по своим картам, а на машине с одной картой всю")
    lines = ops.layer_lines({"ref": "anna/llm", "kind": "engine", "versions": [
        {"number": 1, "status": "approved", "source": {"upload": "x"}, "memory_note": note}]})
    assert f"    память машины: {note}" in lines
    assert not any("память машины" in line for line in ops.layer_lines(
        {"ref": "anna/llm", "kind": "engine", "versions": [
            {"number": 1, "status": "approved", "source": {"upload": "x"}}]}))


@pytest.mark.parametrize("spec, expected", [
    ("text", ["text"]),
    ("\n  - video\n  - text\n  - video", ["video", "text"]),
    ("\n- image\n- api", ["image", "api"]),
    ("[]", ["api"]),
])
def test_manifest_protocols(reader, tmp_path, spec, expected):
    (tmp_path / "looma-engine.yaml").write_text(f"name: x\nkinds: {spec}\nweights: none\n")
    assert reader(tmp_path)["kinds"] == expected
