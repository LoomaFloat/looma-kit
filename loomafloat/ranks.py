"""Ранги движка у себя, без площадки и узлов.

`looma engine run <папка> --ranks N` запускает N процессов команды движка, как
узлы площадки: у каждого переменные договора (`LOOMA_RANK`, `LOOMA_GROUP_SIZE`,
`LOOMA_SERVE_PORT`, `LOOMA_AGENT_URL` и остальные), и канал между рангами
вместо агента. Ранг 0 слушает порт из `--port`, остальные свободные порты;
вызовы и `/health` идут к рангу 0, как на площадке.

Канал повторяет агента: ранг шлёт `POST $LOOMA_AGENT_URL/send` с заголовками
`X-Looma-Task` (свой `LOOMA_TASK_ID`) и `X-Looma-To-Rank` (номер получателя,
отрицательный: всем остальным), канал сразу отвечает 202 (принято, а не
доставлено) и передаёт тело в `POST /looma/message` получателя с заголовком
`X-Looma-From-Rank`. Сообщения одному рангу едут по одному, в порядке
прихода: следующее, когда получатель ответил на прошлое (или через две
минуты), как у агента. Поэтому получатель отвечает сразу, а считает у себя.
Ранг 0 готов, когда `/health` отвечает 200 и `{"status": "ok"}`, как требует
площадка.

Окружение движка (`environment`) решает, чем запускается команда:

- `python` и манифест без `environment`: процесс в папке движка на текущем
  Python, `requirements` автор ставит сам (`pip install -r requirements.txt`).
  Команда `python …` идёт Python из `--python`, иначе первым из `python3` и
  `python` в PATH;
- `none`: команда как есть, в папке движка;
- `image`: `docker run` образа по отпечатку или собранного здесь по Dockerfile
  (`loomafloat/images.py`), с сетью хоста, как на узле.

`${ИМЯ}` в команде заменяется значением переменной ранга, как на узле; такой
переменной нет: отказ словами.
"""

from __future__ import annotations

import ipaddress
import json
import os
import queue
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Dict, List, Optional

from . import images
from .pack import engine_files

ENGINE_MANIFEST = "looma-engine.yaml"
TASK_HEADER = "X-Looma-Task"
RANK_HEADER = "X-Looma-To-Rank"
FROM_HEADER = "X-Looma-From-Rank"
#: Сколько канал ждёт ответа получателя, как агент (`DELIVER_TIMEOUT_S`).
DELIVER_TIMEOUT_S = 120.0
#: Предел одного сообщения, как у агента по умолчанию.
MAX_MESSAGE = 4 * 1024 ** 3

Say = Callable[[str], None]


class RanksError(RuntimeError):
    """Ранги не запустить: словами для автора."""


# ------------------------------------------------------------ манифест
def _scalar(text: str) -> str:
    text = text.split(" #", 1)[0].strip()
    return text[1:-1] if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'" else text


def _flow_list(text: str) -> Optional[List[str]]:
    text = text.split(" #", 1)[0].strip()
    if not (text.startswith("[") and text.endswith("]")):
        return None
    return [_scalar(part) for part in text[1:-1].split(",") if part.strip()]


def read_manifest(root: Path) -> dict:
    """Из `looma-engine.yaml` папки то, что нужно для запуска у себя
    (`parse_manifest`)."""
    path = root / ENGINE_MANIFEST
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        raise RanksError(f"в папке {root} нет {ENGINE_MANIFEST}") from None
    return parse_manifest(text)


#: Пробный вызов у себя на каждом языке площадки, кроме чата: путь и тело.
LOCAL_CALLS = (
    ("image", "/v1/images/generations",
     '{"prompt":"кот","n":1,"response_format":"b64_json"}'),
    ("embedding", "/v1/embeddings", '{"input":["привет"]}'),
    ("rerank", "/v1/rerank", '{"query":"кот","documents":["кот","дом"]}'),
    ("video", "/v1/videos", '{"prompt":"волны","seconds":2}'),
)


def _languages(value) -> List[str]:
    value = value or ["api"]
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise RanksError("kinds: нужен протокол или список протоколов")
    return list(dict.fromkeys(value))


def parse_manifest(text: str) -> dict:
    """Из текста `looma-engine.yaml` то, что нужно для запуска: имя, виды
    вызова, команда, окружение, число рангов и карт ранга. Kit без
    зависимостей, поэтому YAML здесь разбирается не весь: PyYAML берётся, если
    он есть, иначе читаются только `name`, `kinds: [..]`, `command: [..]` или
    `command:` списком строк `- часть`,
    блок `environment` строками или `{..}`, и блок `topology` строками или
    одной строкой `{..}`: `ranks` числом, `{min: a, max: b}` или строками
    `min:` и `max:`, `cards` числом. Блок есть, а рангов в нём не прочитать:
    `ranks` равно None, и число называется в `--ranks`.

    `environment` в ответе: `kind` (`python`, `none`, `image`; пусто, если
    вид не прочитать, тогда причина в `error`), у образа `ref`, `dockerfile` и
    `port`. Манифест без блока даёт `python`, как на площадке. `device`: `requires.device`
    списком, по умолчанию `[cuda]`, как на площадке."""
    try:
        import yaml  # type: ignore[import-not-found]
    except ImportError:
        yaml = None
    if yaml is not None:
        try:
            raw = yaml.safe_load(text) or {}
        except yaml.YAMLError as exc:
            raise RanksError(f"{ENGINE_MANIFEST}: не YAML ({exc})") from None
        if not isinstance(raw, dict):
            raise RanksError(f"{ENGINE_MANIFEST}: нужен словарь полей")
        if "image" in raw:
            raise RanksError("для образа укажите environment.image")
        command = raw.get("command")
        topology = raw.get("topology") if isinstance(raw.get("topology"), dict) else {}
        kinds = raw.get("kinds")
        requires = raw.get("requires") if isinstance(raw.get("requires"), dict) else {}
        device = requires.get("device")
        device = [device] if isinstance(device, str) else device
        return {"name": str(raw.get("name") or ""),
                "kinds": _languages(kinds),
                "device": [str(d) for d in device] if isinstance(device, list) and device
                else ["cuda"],
                "command": [str(p) for p in command] if isinstance(command, list) else None,
                "ranks": _ranks_value(topology.get("ranks")) if topology else (1, 1),
                "cards": _count(topology.get("cards")) if topology else 1,
                "environment": _environment_value(raw.get("environment"),
                                                  "environment" in raw)}
    lines = text.splitlines()
    name = ""
    kinds: List[str] = []
    command: Optional[List[str]] = None
    ranks: Optional[tuple] = (1, 1)
    cards = 1
    environment = _environment_value(None, False)
    device: Optional[List[str]] = None
    for index, line in enumerate(lines):
        if re.match(r"^image\s*:", line):
            raise RanksError("для образа укажите environment.image")
        found = re.match(r"^name\s*:\s*(.*)$", line)
        if found:
            name = _scalar(found.group(1))
        found = re.match(r"^kinds\s*:\s*(.*)$", line)
        if found:
            head = found.group(1).split("#", 1)[0].strip()
            kinds = _flow_list(head)
            if kinds is None:
                kinds = [_scalar(head)] if head else []
                for item in lines[index + 1:]:
                    if not item.strip() or item.lstrip().startswith("#"):
                        continue
                    part = re.match(r"^\s*-\s+(.*)$", item)
                    if not part:
                        break
                    kinds.append(_scalar(part.group(1)))
        found = re.match(r"^command\s*:\s*(.*)$", line)
        if found:
            command = _flow_list(found.group(1))
            if command is None and not found.group(1).split("#", 1)[0].strip():
                command = []
                for item in lines[index + 1:]:
                    part = re.match(r"^\s+-\s+(.*)$", item)
                    if not part:
                        break
                    command.append(_scalar(part.group(1)))
        found = re.match(r"^environment\s*:(.*)$", line)
        if found:
            environment = _environment_text(found.group(1), _block(lines, index))
        found = re.match(r"^requires\s*:(.*)$", line)
        if found:
            device = _device_text(found.group(1), _block(lines, index))
        found = re.match(r"^topology\s*:(.*)$", line)
        if found:
            block = [found.group(1), *_block(lines, index)]
            ranks, cards = _topology_text("\n".join(part.split(" #", 1)[0] for part in block))
    return {"name": name, "kinds": _languages(kinds), "command": command or None, "ranks": ranks,
            "cards": cards, "environment": environment,
            "device": device or ["cuda"]}


def _device_text(head: str, block: List[str]) -> Optional[List[str]]:
    """`requires.device` без PyYAML: `{device: [..]}` строкой, `device: [..]`,
    `device: cuda` или `device:` списком строк `- cuda`."""
    found = re.search(r"\bdevice\s*:\s*\[([^\]]*)\]", head.split(" #", 1)[0])
    if found:
        return [_scalar(p) for p in found.group(1).split(",") if p.strip()]
    for index, line in enumerate(block):
        found = re.match(r"^\s+device\s*:\s*(.*)$", line)
        if not found:
            continue
        value = found.group(1).split(" #", 1)[0].strip()
        if value:
            return _flow_list(value) or [_scalar(value)]
        items = []
        for item in block[index + 1:]:
            part = re.match(r"^\s+-\s+(.*)$", item)
            if not part:
                break
            items.append(_scalar(part.group(1)))
        return items or None
    return None


#: Виды окружения движка (`environment`), как их разбирает площадка.
KINDS = ("python", "none", "image")
#: Порт службы образа в песочнице, если манифест его не назвал.
IMAGE_PORT = 8000


def _environment_value(value, declared: bool) -> dict:
    """Блок `environment`, разобранный PyYAML."""
    if not declared:
        return {"kind": "python", "declared": False}
    if not isinstance(value, dict) or len(value) != 1 or next(iter(value)) not in KINDS:
        return _environment_error()
    kind, body = next(iter(value.items()))
    body = body if isinstance(body, dict) else {}
    found = {"kind": kind, "declared": True}
    if kind == "image":
        found.update(ref=str(body.get("ref") or ""), dockerfile=str(body.get("dockerfile") or ""),
                     port=_port(body.get("port")))
    return found


def _environment_text(head: str, block: List[str]) -> dict:
    """Блок `environment` без PyYAML: одной строкой `{вид: {..}}` или
    строками, где вид стоит первым ключом с отступом."""
    head = head.split(" #", 1)[0].strip()
    if head:
        found = re.match(r"^\{\s*([A-Za-z_]\w*)\s*:(.*)\}$", head)
        if not found or re.search(r"\}\s*,\s*[A-Za-z_]\w*\s*:", found.group(2)):
            return _environment_error()
        kind, body = found.group(1), found.group(2)
    else:
        code = [line.split(" #", 1)[0].rstrip() for line in block
                if line.strip() and not line.lstrip().startswith("#")]
        if not code:
            return _environment_error()
        indent = len(code[0]) - len(code[0].lstrip())
        keys = [re.match(r"^\s*([A-Za-z_]\w*)\s*:", line) for line in code
                if len(line) - len(line.lstrip()) == indent]
        if len(keys) != 1 or keys[0] is None:
            return _environment_error()
        kind = keys[0].group(1)
        body = "\n".join(code)[len(keys[0].group(0)) + indent:]
    if kind not in KINDS:
        return _environment_error()
    found = {"kind": kind, "declared": True}
    if kind == "image":
        found.update(ref=_field(body, "ref"), dockerfile=_field(body, "dockerfile"),
                     port=_port(_field(body, "port")))
    return found


def _field(text: str, key: str) -> str:
    found = re.search(rf"(?:^|[{{,\s]){key}\s*:\s*(\"[^\"]*\"|'[^']*'|[^,}}\s]+)", text)
    return _scalar(found.group(1)) if found else ""


def _port(value) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return IMAGE_PORT


def _environment_error() -> dict:
    return {"kind": "", "declared": True,
            "error": "environment: нужен ровно один вид окружения: image, python или none, "
                     "например environment: {none: {}}"}


def _block(lines: List[str], index: int) -> List[str]:
    """Строки блока после ключа верхнего уровня в строке `index`."""
    block = []
    for item in lines[index + 1:]:
        if item.strip() and not item[0].isspace() and not item.lstrip().startswith("#"):
            break
        block.append(item)
    return block


def _topology_text(text: str) -> tuple:
    """Блок `topology` без PyYAML: (ранги или None, карт ранга)."""
    cards = re.search(r"\bcards\s*:\s*(\d+)", text)
    count = int(cards.group(1)) if cards else 1
    flat = re.search(r"\branks\s*:\s*(\d+)", text)
    if flat:
        return _ranks_value(flat.group(1)), count
    found = re.search(r"\branks\s*:\s*(\{[^}]*\}|\n(?:[ \t]+(?:min|max)\s*:\s*\d+[ \t]*\n?)+)",
                      text)
    pairs = dict(re.findall(r"(min|max)\s*:\s*(\d+)", found.group(1))) if found else {}
    if not pairs:
        return None, count
    return _ranks_value({k: int(v) for k, v in pairs.items()}), count


def _count(value) -> int:
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return 1


def _ranks_value(value) -> tuple:
    if isinstance(value, dict):
        try:
            return int(value.get("min", 1)), int(value.get("max", value.get("min", 1)))
        except (TypeError, ValueError):
            return 1, 1
    try:
        count = int(str(value).strip())
    except (TypeError, ValueError):
        return 1, 1
    return count, count


def choose_ranks(declared: Optional[tuple], asked: Optional[int]) -> int:
    """Сколько рангов запустить: названное в `--ranks` в пределах объявленного,
    иначе наименьшее объявленное, как площадка при запасе памяти. Объявленного
    не прочитать (None): только `--ranks`."""
    if declared is None:
        if asked is None or asked < 1:
            raise RanksError(f"в {ENGINE_MANIFEST} не прочитать topology.ranks без PyYAML: "
                             "назовите число --ranks N или поставьте pyyaml "
                             "(pip install pyyaml)")
        return asked
    low, high = declared
    if asked is None:
        return max(1, low)
    if not low <= asked <= high:
        raise RanksError(f"--ranks {asked}: движок объявил " +
                         (f"рангов {low}" if low == high else f"от {low} до {high} рангов"))
    return asked


def python_command(command: List[str], python: Optional[str]) -> List[str]:
    """`python` в команде движка: названный автором, иначе `python3` или
    `python` из PATH. На узле это Python окружения движка, у себя это
    окружение, где стоят его пакеты. Команда с другой первой частью
    остаётся как есть."""
    if not command or command[0] not in ("python", "python3"):
        return list(command)
    chosen = python or shutil.which("python3") or shutil.which("python") or sys.executable
    return [chosen, *command[1:]]


#: Переменные задачи процесса на узле, кроме `LOOMA_*`: из них узел и
#: подставляет `${ИМЯ}` в команду.
TASK_VARIABLES = ("PATH", "HOME", "TMPDIR")
#: Подстановка в команде движка: `${ИМЯ}`, как на площадке и узле.
VARIABLE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]{0,63})\}")


def expand(command: List[str], env: Dict[str, str]) -> List[str]:
    """Команда движка с `${ИМЯ}`, заменёнными значениями переменных ранга, как
    на узле. Переменной нет: отказ словами. `$` без скобок остаётся как есть."""
    missing: List[str] = []

    def value(found) -> str:
        if found.group(1) not in env:
            missing.append(found.group(1))
            return ""
        return env[found.group(1)]

    expanded = [VARIABLE.sub(value, str(part)) for part in command]
    if missing:
        names = ", ".join(f"${{{name}}}" for name in dict.fromkeys(missing))
        hint = (" (LOOMA_MODEL задаёт --weights)" if "LOOMA_MODEL" in missing else "")
        raise RanksError(f"в команде движка {names}, а таких переменных у ранга нет{hint}; "
                         "на узле такая команда тоже не запустится")
    return expanded


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


# ------------------------------------------------------------ канал
def forward_spec(body, own_rank, members):
    """Раскладка задачи. Слушаем только явно названные адреса петли."""
    if not isinstance(body, dict) or set(body) - {"ports", "hosts", "external"}:
        raise ValueError("ожидаются ports, hosts и external")
    raw, hosts = body.get("ports", {}), body.get("hosts", {})
    if not isinstance(raw, dict) or not isinstance(hosts, dict):
        raise ValueError("ports и hosts должны быть объектами")
    known = {str(r): r for r in members}
    if (set(raw) | set(hosts)) - set(known):
        raise ValueError("неизвестный ранг")
    ports = {known[r]: nums for r, nums in raw.items()}
    external = body.get("external", [])
    seen = set()
    for nums in [external, *ports.values()]:
        if not isinstance(nums, list):
            raise ValueError("порты задаются списком")
        for port in nums:
            if type(port) is not int or not 1 <= port <= 65535 or port in seen:
                raise ValueError("нужны неповторяющиеся номера портов от 1 до 65535")
            seen.add(port)
    if not seen:
        raise ValueError("в раскладке нет ни одного порта")
    addresses = {}
    for key, host in hosts.items():
        if not isinstance(host, str) or not ipaddress.IPv4Address(host).is_loopback:
            raise ValueError("hosts должен содержать адреса петли IPv4")
        addresses[known[key]] = host
    if not (set(ports) | {own_rank}) <= set(addresses):
        raise ValueError("не указан адрес ранга в hosts")
    return ports, external, addresses


class Channel:
    """Канал между рангами на петле: `POST /send` от ранга, доставка в его
    соседа, как у агента (`agent/looma_agent/tasks/channel.py`)."""

    def __init__(self, group: str, ports: Dict[int, int], *, say: Optional[Say] = None) -> None:
        self.group = group
        self.ports = ports
        self.say = say or (lambda _line: None)
        self.sent = 0
        self._server: Optional[ThreadingHTTPServer] = None
        self.port = 0
        #: Очередь доставки на ранг: по одному сообщению, как `_Deliverer` агента.
        self._queues: Dict[int, "queue.Queue"] = {}
        self._lock = threading.Lock()

    def put(self, to_rank: int, from_rank: int, body: bytes, content_type: str) -> None:
        with self._lock:
            pending = self._queues.get(to_rank)
            if pending is None:
                pending = self._queues[to_rank] = queue.Queue()
                threading.Thread(target=self._pump, args=(to_rank, pending),
                                 name=f"deliver-r{to_rank}", daemon=True).start()
        pending.put((from_rank, body, content_type))

    def _pump(self, to_rank: int, pending: "queue.Queue") -> None:
        while True:
            item = pending.get()
            if item is None:
                return
            self.deliver(to_rank, *item)

    def task_of(self, rank: int) -> str:
        return f"{self.group}-r{rank}"

    def rank_of(self, task_id: str) -> Optional[int]:
        prefix = f"{self.group}-r"
        if task_id.startswith(prefix) and task_id[len(prefix):].isdigit():
            rank = int(task_id[len(prefix):])
            return rank if rank in self.ports else None
        return None

    def deliver(self, to_rank: int, from_rank: int, body: bytes, content_type: str) -> None:
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.ports[to_rank]}/looma/message", data=body, method="POST",
            headers={"Content-Type": content_type, FROM_HEADER: str(from_rank)})
        try:
            urllib.request.urlopen(request, timeout=DELIVER_TIMEOUT_S).close()
        except (urllib.error.URLError, OSError) as exc:
            self.say(f"канал: ранг {to_rank} не принял сообщение от ранга {from_rank}: {exc}")

    def start(self) -> int:
        channel = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args) -> None:
                pass

            def _answer(self, status: int, body: bytes = b"") -> None:
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def do_GET(self) -> None:                     # noqa: N802
                self._answer(200 if self.path == "/health" else 404)

            def do_POST(self) -> None:                    # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                if self.path == "/ready":
                    try:
                        int(json.loads(self.rfile.read(length) or b"{}")["port"])
                    except (ValueError, KeyError, TypeError):
                        self._answer(400, b"which port?")
                        return
                    self._answer(200)
                    return
                if self.path == "/forward":
                    try:
                        body = json.loads(self.rfile.read(length) or b"{}")
                    except ValueError:
                        self._answer(400, b"not json")
                        return
                    status, answer = channel.forward(self.headers.get(TASK_HEADER, ""), body)
                    self._answer(status, answer)
                    return
                if self.path != "/send":
                    self._answer(404, b"no such endpoint")
                    return
                sender = channel.rank_of(self.headers.get(TASK_HEADER, ""))
                try:
                    to_rank = int(self.headers.get(RANK_HEADER, ""))
                except ValueError:
                    self._answer(400, b"which rank?")
                    return
                if length > MAX_MESSAGE:
                    self._answer(413, f"a message over {MAX_MESSAGE} bytes".encode())
                    return
                body = self.rfile.read(length)
                if sender is None:
                    self._answer(502, b"unknown task: not in this group")
                    return
                targets = ([r for r in channel.ports if r != sender] if to_rank < 0
                           else [to_rank])
                if any(r not in channel.ports for r in targets):
                    self._answer(502, f"no rank {to_rank}".encode())
                    return
                kind = self.headers.get("Content-Type", "application/octet-stream")
                channel.sent += 1
                for target in targets:
                    channel.put(target, sender, body, kind)
                self._answer(202)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_port
        threading.Thread(target=self._server.serve_forever, name="ranks-channel",
                         daemon=True).start()
        return self.port

    def forward(self, task_id: str, body) -> tuple:
        """`/forward`, как у агента: раскладка портов проверяется, а слушать
        чужие порты не нужно: все ранги на этой машине, соседа на той же
        машине агент тоже не пробрасывает. Ответ (код, тело)."""
        if self.rank_of(task_id) is None:
            return 502, f"задача {task_id} не в группе, и соседей у неё нет".encode()
        try:
            ports, external, _ = forward_spec(body, self.rank_of(task_id), self.ports)
        except ValueError as exc:
            return 502, f"раскладка портов не читается: {exc}".encode()
        answer = {"listening": 0, "ranks": []}
        if not ports:
            answer["external"] = len(external)
        return 200, json.dumps(answer).encode()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def stop(self) -> None:
        with self._lock:
            for pending in self._queues.values():
                pending.put(None)
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()


# ------------------------------------------------------------ ранги
class Ranks:
    """Ранги одной реплики у себя: процессы или контейнеры образа, канал,
    здоровье ранга 0."""

    def __init__(self, root: Path, *, count: int, command: List[str], port: int,
                 env: Optional[Dict[str, str]] = None, say: Optional[Say] = None,
                 cards: Optional[Dict[int, List[str]]] = None,
                 image: Optional[dict] = None) -> None:
        self.root = root
        self.count = count
        #: Карты ранга (`CUDA_VISIBLE_DEVICES`), как их называет агент на узле.
        self.cards = cards or {}
        self.command = command
        self.say = say or (lambda _line: None)
        self.group = f"local-{uuid.uuid4().hex[:8]}"
        self.ports = {rank: (port if rank == 0 else free_port()) for rank in range(count)}
        self.channel = Channel(self.group, self.ports, say=self.say)
        self.env = dict(env or {})
        #: Образ движка (`run`): `image`, `config`, `cache`, `gpus`; None: процесс.
        self.image = image
        self.procs: Dict[int, subprocess.Popen] = {}
        self.containers: List[str] = []
        self.works: List[Path] = []
        self.last_health = ""

    def contract(self, rank: int) -> Dict[str, str]:
        """Переменные договора ранга, как их ставит агент на узле."""
        return {**self.env,
                "LOOMA_RANK": str(rank), "LOOMA_GROUP_SIZE": str(self.count),
                "LOOMA_GROUP_ID": self.group, "LOOMA_TASK_ID": self.channel.task_of(rank),
                "LOOMA_SERVE_PORT": str(self.ports[rank]), "LOOMA_AGENT_URL": self.channel.url,
                "LOOMA_AGENT_MAX_MESSAGE": str(MAX_MESSAGE), "PYTHONUNBUFFERED": "1"}

    def env_of(self, rank: int) -> Dict[str, str]:
        """Переменные процесса ранга: окружение автора и договор."""
        env = {**os.environ, **self.contract(rank)}
        if rank in self.cards:
            env["CUDA_VISIBLE_DEVICES"] = ",".join(self.cards[rank])
        return env

    def image_env(self, rank: int) -> Dict[str, str]:
        """Переменные ранга в образе в том порядке, как их ставит узел: рабочая
        папка, ENV образа, договор, `/tmp` и постоянный каталог; карты задачи
        под номерами с нуля."""
        assert self.image is not None
        env = {"HOME": images.WORK_MOUNT, "PATH": images.DEFAULT_PATH,
               **self.image["config"]["env"], **self.contract(rank), "TMPDIR": "/tmp",
               **images.inner_env()}
        seen = (self.cards.get(rank) or self.image.get("visible") or []) \
            if self.image.get("gpus") else []
        if seen:
            env["CUDA_VISIBLE_DEVICES"] = ",".join(str(i) for i in range(len(seen)))
        return env

    def argv_of(self, rank: int) -> tuple:
        """Команда ранга и его переменные: (argv, env, cwd). `${ИМЯ}` в
        команде процесса берётся только из того, что узел даёт задаче (PATH,
        HOME, TMPDIR и `LOOMA_*`), а не из всего окружения автора: иначе у
        себя работало бы то, что на узле даст отказ."""
        if self.image is None:
            env = self.env_of(rank)
            task = {key: value for key, value in env.items()
                    if key in TASK_VARIABLES or key.startswith("LOOMA_")}
            return expand(self.command, task), env, str(self.root)
        config = self.image["config"]
        env = self.image_env(rank)
        default = [*config["entrypoint"], *config["cmd"]]
        if not self.command and any(VARIABLE.search(part) for part in default):
            # Площадка отклоняет такую подачу: узел подставил бы переменные
            # задачи в команду, которую автор движка не писал.
            raise RanksError("в ENTRYPOINT или CMD образа есть ${ИМЯ}, а command в манифесте "
                             "нет: площадка такую подачу отклонит. Назовите command")
        command = expand(self.command, env) if self.command else default
        if not command:
            raise RanksError("у образа нет ни command в манифесте, ни ENTRYPOINT и CMD: "
                             "назовите command")
        # Файлы папки на узел не едут: код движка лежит в самом образе, а
        # рабочая папка ранга пуста.
        work = Path(tempfile.mkdtemp(prefix=f"looma-{self.group}-r{rank}-"))
        self.works.append(work)
        name = f"looma-{self.group}-r{rank}"
        self.containers.append(name)
        workdir = config["workdir"] if config["workdir"] not in ("", "/") else images.WORK_MOUNT
        try:
            argv = images.run_argv(self.image["image"], name=name, command=command, env=env,
                                   workdir=workdir, work=work, cache=self.image["cache"],
                                   cards=self.cards.get(rank) or self.image.get("visible"),
                                   gpus=bool(self.image.get("gpus")))
        except images.ImageError as exc:
            raise RanksError(str(exc)) from None
        return argv, None, None

    def start(self) -> None:
        self.channel.start()
        for rank in range(self.count):
            argv, env, cwd = self.argv_of(rank)
            # Своя группа процессов: снятие гасит и то, что ранг запустил сам
            # (torch.distributed.run, multiprocessing), как агент снимает задачу.
            try:
                self.procs[rank] = subprocess.Popen(argv, cwd=cwd, env=env,
                                                    stdout=subprocess.PIPE,
                                                    stderr=subprocess.STDOUT,
                                                    start_new_session=os.name == "posix")
            except OSError as exc:
                raise RanksError(f"ранг {rank} не запустился: {argv[0]}: {exc.strerror or exc}"
                                 ) from None
            threading.Thread(target=self._pipe, args=(rank,), daemon=True).start()

    def _pipe(self, rank: int) -> None:
        proc = self.procs[rank]
        assert proc.stdout is not None
        for raw in proc.stdout:
            self.say(f"[ранг {rank}] {raw.decode('utf-8', 'replace').rstrip()}")

    def gone(self) -> Optional[int]:
        """Номер ранга, чей процесс завершился, или None."""
        for rank, proc in self.procs.items():
            if proc.poll() is not None:
                return rank
        return None

    def health(self) -> Optional[dict]:
        """`/health` ранга 0: ответ, когда он 200 и `{"status": "ok"}` (как
        требует площадка), иначе None. Последний ответ без `ok` помнится для
        отказа по времени."""
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.ports[0]}/health",
                                        timeout=5) as answer:
                raw = answer.read()
                body = json.loads(raw or b"{}") if answer.status == 200 else None
        except (urllib.error.URLError, OSError, ValueError):
            return None
        if isinstance(body, dict) and body.get("status") == "ok":
            return body
        self.last_health = raw.decode("utf-8", "replace")[:200]
        return None

    def wait_ready(self, timeout: float) -> dict:
        """Ждать, пока ранг 0 не ответит здоровьем; ранг упал, отказ с номером."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            dead = self.gone()
            if dead is not None:
                raise RanksError(f"ранг {dead} {_ended(self.procs[dead].returncode)}: "
                                 "причина в его строках выше")
            answer = self.health()
            if answer is not None:
                return answer
            time.sleep(0.5)
        if self.last_health:
            raise RanksError(f"ранг 0 за {int(timeout)} с не сказал о готовности: /health "
                             f"ответил 200 и {self.last_health}, а площадка ждёт "
                             '{"status": "ok"}')
        raise RanksError(f"ранг 0 не ответил здоровьем за {int(timeout)} с")

    def stop(self) -> None:
        for name in self.containers:
            images.stop(name)
        for proc in self.procs.values():
            _signal(proc, signal.SIGTERM)
        for proc in self.procs.values():
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                _signal(proc, signal.SIGKILL)
        self.channel.stop()
        for work in self.works:
            shutil.rmtree(work, ignore_errors=True)


def _signal(proc: subprocess.Popen, sig: int) -> None:
    """Сигнал рангу и всему, что он запустил (его группе процессов)."""
    try:
        if os.name == "posix":
            os.killpg(proc.pid, sig)
        elif proc.poll() is None:
            proc.send_signal(sig)
    except (ProcessLookupError, PermissionError):
        pass


def local_cards(count: int, per_rank: int, *, which=shutil.which,
                run=subprocess.run) -> tuple:
    """Карты NVIDIA этой машины по рангам, как их делит площадка: у каждого
    ранга свои `per_rank`. Ответ: ({ранг: [номера]}, заметка). Карт нет или
    `CUDA_VISIBLE_DEVICES` уже задан: пусто, ранги видят то, что видит автор."""
    if os.environ.get("CUDA_VISIBLE_DEVICES") is not None or not which("nvidia-smi"):
        return {}, ""
    try:
        found = run(["nvidia-smi", "--query-gpu=index", "--format=csv,noheader"],
                    capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return {}, ""
    indexes = [line.strip() for line in (found.stdout or "").splitlines() if line.strip()]
    if not indexes:
        return {}, ""
    need = count * per_rank
    if len(indexes) < need:
        return {}, (f"карт NVIDIA здесь {len(indexes)}, а рангам нужно {need}: ранги видят "
                    "все карты и делят их; на площадке у каждого ранга свои карты")
    return {rank: indexes[rank * per_rank:(rank + 1) * per_rank] for rank in range(count)}, ""


def _ended(code: int) -> str:
    """Как завершился процесс ранга, словами."""
    if code >= 0:
        return f"завершился с кодом {code}"
    if code == -signal.SIGKILL:
        return ("остановлен сигналом 9 (SIGKILL; чаще всего так система снимает процесс, "
                "когда не хватает памяти)")
    return f"остановлен сигналом {-code}"


def _interrupt(*_args) -> None:
    raise KeyboardInterrupt


def run(root: Path, *, ranks: Optional[int], port: int, python: Optional[str] = None,
        model: str = "", options: Optional[dict] = None, ready_timeout: float = 600,
        say: Say = print, until: Optional[Callable[["Ranks"], bool]] = None,
        build: bool = False) -> int:
    """Запустить ранги движка и держать их, пока автор не прервёт (Ctrl+C) или
    ранг не завершится. `until` для проверок: вернул True, ранги гасятся.
    `build`: образ собирается по Dockerfile, даже если в манифесте есть ref."""
    root = root.resolve()
    manifest = read_manifest(root)
    environment = manifest["environment"]
    if not environment["kind"]:
        raise RanksError(environment["error"])
    image = environment["kind"] == "image"
    if not manifest["command"] and not image:
        raise RanksError(f"в {ENGINE_MANIFEST} не прочитать command: нужен список, "
                         "например command: [python, -m, мой_движок.server]")
    count = choose_ranks(manifest["ranks"], ranks)
    cards, note = local_cards(count, int(manifest.get("cards") or 1))
    env = {"LOOMA_MODEL_ID": root.name, "LOOMA_ENGINE_OPTIONS": json.dumps(options or {}),
           "LOOMA_EXTENSIONS": "[]"}
    if model:
        env["LOOMA_MODEL"] = model
    found = _image(root, manifest, build=build, say=say) if image else None
    if found is not None and not found["gpus"]:
        cards, note = {}, ""
    command = (manifest["command"] or []) if image else \
        python_command(manifest["command"], python if environment["kind"] == "python" else None)
    group = Ranks(root, count=count, command=command, port=port, env=env, say=say,
                  cards=cards, image=found)
    say(f"рангов {count}: ранг 0 на 127.0.0.1:{port}, остальные "
        + ", ".join(f"{r}:{group.ports[r]}" for r in range(1, count)) if count > 1 else
        f"один ранг на 127.0.0.1:{port}")
    if cards:
        say("карты рангов: " + "; ".join(f"ранг {r}: {','.join(c)}" for r, c in cards.items()))
    if note:
        say(note)
    if threading.current_thread() is threading.main_thread():
        # `kill` без Ctrl+C тоже гасит ранги, а не оставляет их без хозяина.
        signal.signal(signal.SIGTERM, _interrupt)
    try:
        group.start()
        answer = group.wait_ready(ready_timeout)
        say(f"реплика готова: ранг 0 ответил здоровьем {json.dumps(answer, ensure_ascii=False)}")
        if "text" in manifest["kinds"]:
            say(f"вызов: curl -s 127.0.0.1:{port}/v1/chat/completions -H 'Content-Type: "
                "application/json' -d '{\"messages\":[{\"role\":\"user\",\"content\":"
                "\"привет\"}]}'")
        # Другие языки площадки: те же адреса на порту движка (docs/engines.md).
        for kind, path, body in LOCAL_CALLS:
            if kind in manifest["kinds"]:
                # Видео движок отдаёт файлом: в терминал его не выводят.
                out = " -o video.mp4" if kind == "video" else ""
                say(f"вызов: curl -s{out} 127.0.0.1:{port}{path} -H 'Content-Type: "
                    f"application/json' -d '{body}'")
        if not set(manifest["kinds"]) & {"text", *(k for k, _p, _b in LOCAL_CALLS)}:
            say(f"вызовы идут на 127.0.0.1:{port} по адресам самой службы")
        while True:
            dead = group.gone()
            if dead is not None:
                raise RanksError(f"ранг {dead} {_ended(group.procs[dead].returncode)}. "
                                 "На площадке реплика из рангов в таком случае поднимается "
                                 "заново целиком")
            if until is not None and until(group):
                return 0
            time.sleep(0.5)
    except KeyboardInterrupt:
        return 0
    finally:
        group.stop()


def _image(root: Path, manifest: dict, *, build: bool, say: Say) -> dict:
    """Образ движка для запуска у себя: по отпечатку из реестра или собранный
    здесь по Dockerfile. Ответ для `Ranks(image=...)`."""
    environment = manifest["environment"]
    refusal = images.host_network_refusal()
    if refusal:
        raise RanksError(refusal)
    ref, dockerfile = environment.get("ref") or "", environment.get("dockerfile") or ""
    try:
        if ref and not build:
            images.pull(ref, say=say)
            image = ref
        elif dockerfile:
            if not (root / dockerfile).is_file():
                raise RanksError(f"environment.image.dockerfile: в папке нет {dockerfile}")
            # Тот же контекст, что уходит в реестр: без .env, .git и
            # того, что в .loomaignore.
            files = images.context_files(root, engine_files(root), dockerfile)
            tag = f"looma-local/{_local_name(manifest['name'] or root.name)}:" \
                  f"{images.source_tag(root, files)}"
            say(f"образ собирается здесь по {dockerfile}: {tag}")
            image = images.build_local(root, dockerfile, tag, files=files, say=say)
        else:
            raise RanksError("environment.image: нужен ref (образ по отпечатку) или "
                             "dockerfile; --build собирает только по Dockerfile")
        config = images.config_of(image)
    except images.ImageError as exc:
        raise RanksError(str(exc)) from None
    visible = [p.strip() for p in os.environ.get("CUDA_VISIBLE_DEVICES", "").split(",")
               if p.strip()]
    return {"image": image, "config": config,
            "cache": images.cache_dir(_local_name(manifest["name"] or root.name)),
            "visible": visible, "gpus": _image_gpus(manifest["device"], say)}


def _image_gpus(device: List[str], say: Say) -> bool:
    """Давать ли образу карты: только движку с `cuda` в `requires.device` и
    только если Docker здесь их видит. Движку лишь на cuda без карт отказ;
    движок, которому годится и процессор, идёт без карты."""
    if "cuda" not in device:
        return False
    if images.docker_gpus():
        return True
    if any(kind in ("cpu", "mps") for kind in device):
        say("Docker здесь карт NVIDIA не видит (в `docker info` нет рантайма nvidia и "
            "устройств CDI): ранги запускаются без карты")
        return False
    raise RanksError("движку нужна карта NVIDIA (requires.device: [cuda]), а Docker здесь "
                     "карт не видит: в `docker info` нет рантайма nvidia и устройств CDI. "
                     "Поставьте NVIDIA Container Toolkit (`sudo nvidia-ctk runtime configure "
                     "--runtime=docker`, затем перезапуск docker) или проверьте движок на "
                     "своём узле: `looma engine try`")


def _local_name(name: str) -> str:
    """Имя движка для тега и папки кэша: строчными, без лишних знаков."""
    return re.sub(r"[^a-z0-9._-]+", "-", name.lower()).strip("-._") or "engine"


__all__ = ["Channel", "KINDS", "Ranks", "RanksError", "choose_ranks", "expand", "local_cards",
           "parse_manifest", "python_command", "read_manifest", "run"]
