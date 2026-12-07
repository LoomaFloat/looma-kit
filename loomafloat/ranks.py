"""Ранги движка с топологией у себя, без площадки и узлов.

`looma engine run <папка> --ranks N` запускает N процессов команды движка в его
папке, как узлы площадки: у каждого переменные договора (`LOOMA_RANK`,
`LOOMA_GROUP_SIZE`, `LOOMA_SERVE_PORT`, `LOOMA_AGENT_URL` и остальные), и
канал между рангами вместо агента. Ранг 0 слушает порт из `--port`, остальные
свободные порты; вызовы и `/health` идут к рангу 0, как на площадке.

Канал повторяет агента: ранг шлёт `POST $LOOMA_AGENT_URL/send` с заголовками
`X-Looma-Task` (свой `LOOMA_TASK_ID`) и `X-Looma-To-Rank` (номер получателя,
отрицательный: всем остальным), канал сразу отвечает 202 (принято, а не
доставлено) и передаёт тело в `POST /looma/message` получателя с заголовком
`X-Looma-From-Rank`. Сообщения одному рангу едут по одному, в порядке
прихода: следующее, когда получатель ответил на прошлое (или через две
минуты), как у агента. Поэтому получатель отвечает сразу, а считает у себя.
Ранг 0 готов, когда `/health` отвечает 200 и `{"status": "ok"}`, как требует
площадка.

Окружение Python движок берёт текущее: `requirements` ставит автор сам
(`pip install -r requirements.txt`). Команда `python …` идёт Python из
`--python`, иначе первым из `python3` и `python` в PATH.
"""

from __future__ import annotations

import json
import os
import queue
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Dict, List, Optional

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
    """Из `looma-engine.yaml` то, что нужно для запуска: команда, число
    рангов и карт ранга. Kit без зависимостей, поэтому YAML здесь разбирается
    не весь: PyYAML берётся, если он есть, иначе читаются только
    `command: [..]` или `command:` списком строк `- часть`, и блок `topology`
    строками или одной строкой `{..}`: `ranks` числом, `{min: a, max: b}` или
    строками `min:` и `max:`, `cards` числом. Блок есть, а рангов в нём не
    прочитать: `ranks` равно None, и число называется в `--ranks`."""
    path = root / ENGINE_MANIFEST
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        raise RanksError(f"в папке {root} нет {ENGINE_MANIFEST}") from None
    try:
        import yaml  # type: ignore[import-not-found]
    except ImportError:
        yaml = None
    if yaml is not None:
        try:
            raw = yaml.safe_load(text) or {}
        except yaml.YAMLError as exc:
            raise RanksError(f"{ENGINE_MANIFEST}: не YAML ({exc})") from None
        command = raw.get("command")
        topology = raw.get("topology") if isinstance(raw.get("topology"), dict) else {}
        return {"command": [str(p) for p in command] if isinstance(command, list) else None,
                "ranks": _ranks_value(topology.get("ranks")) if topology else (1, 1),
                "cards": _count(topology.get("cards")) if topology else 1,
                "boxed": "image" in raw}
    lines = text.splitlines()
    command: Optional[List[str]] = None
    ranks: Optional[tuple] = (1, 1)
    cards = 1
    boxed = False
    for index, line in enumerate(lines):
        if re.match(r"^image\s*:", line):
            boxed = True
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
        found = re.match(r"^topology\s*:(.*)$", line)
        if found:
            block = [found.group(1)]
            for item in lines[index + 1:]:
                if item.strip() and not item[0].isspace() and not item.lstrip().startswith("#"):
                    break
                block.append(item)
            ranks, cards = _topology_text("\n".join(part.split(" #", 1)[0] for part in block))
    return {"command": command or None, "ranks": ranks, "cards": cards, "boxed": boxed}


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
    окружение, где стоят его пакеты."""
    if not command or command[0] not in ("python", "python3"):
        return list(command)
    chosen = python or shutil.which("python3") or shutil.which("python") or sys.executable
    return [chosen, *command[1:]]


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


# ------------------------------------------------------------ канал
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
            ports = {int(rank): [int(p) for p in plist]
                     for rank, plist in ((body or {}).get("ports") or {}).items()}
            external = [int(p) for p in ((body or {}).get("external") or [])]
            {int(rank): str(host) for rank, host in ((body or {}).get("hosts") or {}).items()}
        except (AttributeError, TypeError, ValueError) as exc:
            return 502, f"раскладка портов не читается: {exc}".encode()
        if not ports and not external:
            return 502, "в раскладке нет ни одного порта".encode()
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
    """Ранги одной реплики у себя: процессы, канал, здоровье ранга 0."""

    def __init__(self, root: Path, *, count: int, command: List[str], port: int,
                 env: Optional[Dict[str, str]] = None, say: Optional[Say] = None,
                 cards: Optional[Dict[int, List[str]]] = None) -> None:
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
        self.procs: Dict[int, subprocess.Popen] = {}
        self.last_health = ""

    def env_of(self, rank: int) -> Dict[str, str]:
        """Переменные договора ранга, как их ставит агент на узле."""
        env = {**os.environ, **self.env,
               "LOOMA_RANK": str(rank), "LOOMA_GROUP_SIZE": str(self.count),
               "LOOMA_GROUP_ID": self.group, "LOOMA_TASK_ID": self.channel.task_of(rank),
               "LOOMA_SERVE_PORT": str(self.ports[rank]), "LOOMA_AGENT_URL": self.channel.url,
               "LOOMA_AGENT_MAX_MESSAGE": str(MAX_MESSAGE), "PYTHONUNBUFFERED": "1"}
        if rank in self.cards:
            env["CUDA_VISIBLE_DEVICES"] = ",".join(self.cards[rank])
        return env

    def start(self) -> None:
        self.channel.start()
        for rank in range(self.count):
            # Своя группа процессов: снятие гасит и то, что ранг запустил сам
            # (torch.distributed.run, multiprocessing), как агент снимает задачу.
            self.procs[rank] = subprocess.Popen(self.command, cwd=str(self.root),
                                                env=self.env_of(rank),
                                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                                start_new_session=os.name == "posix")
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
        for proc in self.procs.values():
            _signal(proc, signal.SIGTERM)
        for proc in self.procs.values():
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                _signal(proc, signal.SIGKILL)
        self.channel.stop()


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
        say: Say = print, until: Optional[Callable[["Ranks"], bool]] = None) -> int:
    """Запустить ранги движка и держать их, пока автор не прервёт (Ctrl+C) или
    ранг не завершится. `until` для проверок: вернул True, ранги гасятся."""
    root = root.resolve()
    manifest = read_manifest(root)
    if manifest["boxed"]:
        raise RanksError("движок-образ работает одним рангом в песочнице; у себя его "
                         "запускают Docker'ом по Dockerfile")
    if not manifest["command"]:
        raise RanksError(f"в {ENGINE_MANIFEST} не прочитать command: нужен список, "
                         "например command: [python, -m, мой_движок.server]")
    count = choose_ranks(manifest["ranks"], ranks)
    cards, note = local_cards(count, int(manifest.get("cards") or 1))
    env = {"LOOMA_MODEL_ID": root.name, "LOOMA_ENGINE_OPTIONS": json.dumps(options or {}),
           "LOOMA_EXTENSIONS": "[]"}
    if model:
        env["LOOMA_MODEL"] = model
    group = Ranks(root, count=count, command=python_command(manifest["command"], python),
                  port=port, env=env, say=say, cards=cards)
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
        say(f"вызов: curl -s 127.0.0.1:{port}/v1/chat/completions -H 'Content-Type: "
            "application/json' -d '{\"messages\":[{\"role\":\"user\",\"content\":\"привет\"}]}'")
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


__all__ = ["Channel", "Ranks", "RanksError", "choose_ranks", "local_cards", "python_command",
           "read_manifest", "run"]
