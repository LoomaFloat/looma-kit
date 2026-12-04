"""Подставной API Looma в памяти: те же пути и ответы, что у оркестратора.

Настоящий путь CLI проверяется на стенде; здесь — что CLI и SDK шлют и как
читают ответы, без сети и без репозитория оркестратора.
"""

from __future__ import annotations

import base64
import io
import json
import re
import struct
import tarfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

KEY = "looma_sk_test"
DEV_TOKEN = "looma_dev_test"
#: Что «сервер» отдаёт на `looma dev`, если проверка не задала своё.
DEV_MANIFEST = {"runtime": {"kind": "python", "python": "3.12"},
                "processes": {"web": {"kind": "web", "cmd": "python app.py", "port": 8080}}}
PNG = b"\x89PNG\r\n\x1a\nfake"
#: Набор узлов ComfyUI площадки (расширение движка comfyui).
COMFY_SET = {"ref": "looma-sets/kjnodes", "version": 2, "title": "KJNodes", "review": "reviewed",
             "package": "comfyui_kjnodes", "nodes": ["ImageResizeKJv2", "GetImageSizeAndCount"],
             "outputs": {}, "folders": [], "suffixes": []}
MP4 = b"\x00\x00\x00\x18ftypmp42fake"


class State:
    def __init__(self):
        self.apps = {}
        self.calls = []
        self.archives = {}
        self.fail_build = False
        self.lock = threading.Lock()
        self.dev_manifest = DEV_MANIFEST
        self.dev_dockerfile = "FROM python:3.12-slim\n"
        self.dev_texts = []
        self.dev_calls = 0
        #: Свои модели автора в каталоге и его имя.
        self.entries = []
        self.handle = ""
        self.adapters = [{"id": "adp-1", "object": "adapter", "name": "legal",
                          "base_model": "Qwen/Qwen3-0.6B", "models": ["chat-model:legal"]}]

    def app(self, name):
        for app in self.apps.values():
            if app["name"] == name or app["id"] == name:
                return app
        return None


def _public(app):
    return {k: app[k] for k in ("id", "object", "name", "slug", "project_id", "staging_release",
                                "prod_release", "created_at")} | {
        "urls": {"prod": f"https://{app['slug']}.apps.example.ru/",
                 "staging": f"https://{app['slug']}-staging.apps.example.ru/"},
        "tls": {"state": "ok"}}


def make_handler(state: State):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, status, doc=None, *, raw=None, kind="application/json", headers=None):
            body = raw if raw is not None else json.dumps(doc if doc is not None else {}).encode()
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _error(self, status, message):
            self._send(status, {"error": {"message": message, "type": "invalid_request_error"}})

        def _body(self):
            length = int(self.headers.get("Content-Length") or 0)
            return self.rfile.read(length) if length else b""

        def _route(self, method):
            url = urlparse(self.path)
            path, query = url.path, {k: v[-1] for k, v in parse_qs(url.query).items()}
            body = self._body()
            state.calls.append((method, path, self.headers.get("Authorization", ""), body))
            if path == "/files/video.mp4":            # «хранилище»: без ключа
                if self.headers.get("Authorization"):
                    return self._error(400, "хранилище не берёт ключ API")
                return self._send(200, raw=MP4, kind="video/mp4")
            if path.startswith(("/files/run_", "/files/cmp_")):  # файлы прогонов там же
                if self.headers.get("Authorization"):
                    return self._error(400, "хранилище не берёт ключ API")
                return self._send(200, raw=b"PNG:" + path.encode(), kind="image/png")
            if path == "/api/device/code":
                state.device_polls = 0
                return self._send(200, {"device_code": "dev-secret", "user_code": "ABCD-EFGH",
                                        "verification_uri": "https://console.example.ru/device",
                                        "verification_uri_complete":
                                            "https://console.example.ru/device?code=ABCD-EFGH",
                                        "expires_in": 600, "interval": 0.01})
            if path == "/api/device/token":
                if json.loads(body).get("device_code") != "dev-secret":
                    return self._send(400, {"error": {"message": "код истёк",
                                                      "type": "expired_token"}})
                state.device_polls += 1
                if state.device_polls == 1:
                    return self._send(503, {"error": {"message": "перезапуск"}})
                if state.device_polls < 3:
                    return self._send(400, {"error": {"message": "ждём подтверждения",
                                                      "type": "authorization_pending"}})
                return self._send(200, {"key": KEY, "project_id": 7, "email": "author@example.ru"})
            if (self.headers.get("Authorization") == f"Bearer {DEV_TOKEN}"
                    and path.startswith(("/v1/chat/", "/v1/images", "/v1/models"))):
                state.dev_calls += 1
            elif self.headers.get("Authorization") != f"Bearer {KEY}":
                return self._error(401, "нужно войти")
            if self.headers.get("X-Looma-Account-Key"):
                # Сервис с ключом человека: что пришло, помнит тест SDK.
                state.__dict__.setdefault("persons", []).append(
                    (method, path, self.headers.get("X-Looma-Account-Key")))
            with state.lock:
                return self._dispatch(method, path, query, body)

        def _entries(self, method, path, body):
            """Свои модели автора: `/api/services` как у оркестратора."""
            if path.endswith("/logs"):
                return self._send(200, {"model": "anna/parrot", "replicas": [
                    {"replica": "group-0000abcd", "rank": 0, "state": "failed",
                     "error": "процесс службы завершился с кодом 1", "node": "home-1",
                     "text": "ModuleNotFoundError: No module named 'scipy'"}]})
            doc = json.loads(body) if body else {}
            parts = [p for p in path.split("/") if p][2:]
            if not parts:
                if method == "GET":
                    return self._send(200, {"services": state.entries, "handle": state.handle})
                if not state.handle:
                    return self._error(409, "сначала задайте имя автора: записи зовутся "
                                            "`автор/запись`")
                if doc.get("preset") is not None:
                    return self._error(409, "настройка поверх модели теперь рецепт: его заводят "
                                            "командой looma recipe add <имя> --base … --preset …")
                picked = (state.__dict__.get("recipes") or {}).get(str(doc.get("recipe") or ""))
                if picked and picked.get("kind") == "preset":
                    return self._error(409, f"{picked['ref']} — рецепт-настройка: моделью его "
                                            f"делать не нужно, его зовут по имени {picked['ref']}")
                light = False
                recipe = {} if light else {k: v for k, v in doc.items() if k not in (
                    "name", "summary", "base", "preset", "min_replicas", "max_replicas",
                    "contours")}
                if doc.get("adapter"):
                    recipe = {"repo": "Qwen/Qwen3-0.6B", "adapter": "adp-1"}
                entry = {"id": len(state.entries) + 1, "label": f"{state.handle}/{doc['name']}",
                         "form": "light" if light else "heavy", "recipe": recipe,
                         "status": "ready" if light else "cold", "replicas": [],
                         "min_replicas": doc.get("min_replicas", 0),
                         "max_replicas": doc.get("max_replicas", 1), "price": {},
                         "summary": doc.get("summary", ""), "visibility": "private",
                         "review": "", "review_note": "", "note": "",
                         "passport": {"kind": "text", "form": "light" if light else "heavy",
                                      "contours": doc.get("contours") or ["platform", "open"]}}
                if light:
                    entry.update(base=doc["base"], preset=doc["preset"])
                state.entries.append(entry)
                return self._send(200, entry)
            entry = next((e for e in state.entries if str(e["id"]) == parts[0]), None)
            if entry is None:
                return self._error(404, f"сервиса {parts[0]} за вами не числится")
            if method == "DELETE":
                state.entries.remove(entry)
                return self._send(200, {**entry, "state": "deleted", "dependents": 0})
            if parts[1:] == ["publish"]:
                entry.update(review="pending")
            elif parts[1:] == ["unpublish"]:
                entry.update(review="", visibility="private")
            else:
                if "preset" in doc and entry["form"] != "light":
                    return self._error(400, "preset есть только у настройки поверх модели")
                entry.update({k: v for k, v in doc.items() if k in (
                    "price", "summary", "preset", "min_replicas", "max_replicas")})
                if "graph" in doc:
                    state.regraphs = getattr(state, "regraphs", []) + [doc]
                    if entry.get("visibility") == "public":
                        # Правка опубликованной модели ждёт проверки площадки.
                        entry.update(review="pending", pending={
                            "status": "pending", "changes": ["graph"],
                            "recipe_ref": f"{entry['label']}@2"})
                    else:
                        entry["recipe"] = {**entry["recipe"], "revision":
                                           int(entry["recipe"].get("revision") or 0) + 1}
                if "contours" in doc:
                    entry["passport"]["contours"] = doc["contours"] or ["platform", "open"]
            return self._send(200, entry)

        def _layers(self, method, path, body):
            """Движки и расширения автора: `/api/layers` как у оркестратора."""
            doc = json.loads(body) if body else {}
            layers = state.__dict__.setdefault("layers", [])
            parts = [p for p in path.split("/") if p][2:]
            if not parts:
                if method == "GET":
                    return self._send(200, {"layers": layers, "handle": state.handle})
                if not state.handle:
                    return self._error(409, "сначала задайте имя автора: слои зовутся "
                                            "`автор/слой`")
                if doc.get("archive"):
                    # Версия из папки: на свои узлы (`try`) или на ревью (`submit`).
                    if doc.get("repo") or doc.get("commit"):
                        return self._error(400, "либо папка движка архивом, либо репозиторий")
                    with tarfile.open(fileobj=io.BytesIO(base64.b64decode(doc["archive"])),
                                      mode="r:gz") as tar:
                        names = [m.name for m in tar.getmembers()]
                        manifest = tar.extractfile("engine/looma-extension.yaml") \
                            if "engine/looma-extension.yaml" in names else None
                        comfy = bool(manifest) and b"extends: comfyui" in manifest.read()
                    state.engine_archives = getattr(state, "engine_archives", []) + [names]
                elif len(doc.get("commit") or "") != 40:
                    return self._error(400, "commit: коммит целиком, 40 знаков")
                else:
                    comfy = False
                kind = doc.get("kind") or "engine"
                name = ("kjnodes" if comfy else "upper") if kind == "extension" else "echo"
                ref = f"{state.handle}/{name}"
                layer = next((x for x in layers if x["ref"] == ref), None)
                if layer is None:
                    layer = {"ref": ref, "kind": kind, "title": "Учебный движок",
                             "public": False, "approved": None, "versions": []}
                    layers.append(layer)
                number = len(layer["versions"]) + 1
                own = bool(doc.get("own"))
                source = ({"upload": "abcdef0123456789", "path": "",
                           **({"origin": doc["origin"]} if doc.get("origin") else {})}
                          if doc.get("archive") else
                          {"repo": doc["repo"], "commit": doc["commit"],
                           "path": doc.get("path", "")})
                layer["versions"].insert(0, {
                    "number": number, "status": "approved" if own else "pending", "note": "",
                    "files": 2, "review": "own" if own else "reviewed",
                    "contours": ["own"] if own else [],
                    "source": source, "fee": doc.get("fee") or {},
                    "extends": ("looma/comfyui" if comfy else f"{state.handle}/echo")
                    if kind == "extension" else None})
                if own:
                    layer["own"] = number
                return self._send(200, {**layer, "submitted": number})
            if parts[2:3] == ["code"] and method == "GET":
                # Код одобренной версии любого движка: читает любой, кто вошёл.
                ref = "/".join(parts[:2])
                if ref != "bob/solver":
                    return self._error(404, f"у слоя {ref} нет одобренной версии с ревью")
                if parts[3:4] == ["file"]:
                    return self._send(200, {"name": "solver/serve.py", "number": 2,
                                            "binary": False, "text": "print('решаю')\n"})
                return self._send(200, {
                    "ref": ref, "kind": "engine", "title": "Решатель", "number": 2,
                    "source": {"upload": "0123456789abcdef", "path": "",
                               "origin": "https://example.com/bob/solver"},
                    "command": ["python", "-m", "solver.serve"], "requirements": ["numpy"],
                    "files": [{"name": "solver/serve.py", "size": 21}]})
            layer = next((x for x in layers if x["ref"] == "/".join(parts[:2])), None)
            if layer is None:
                return self._error(404, f"слоя {'/'.join(parts[:2])} у вас нет")
            if doc.get("public") and layer["approved"] is None:
                return self._error(409, "нет одобренной версии: открывать нечего")
            layer["public"] = bool(doc.get("public"))
            return self._send(200, layer)

        def _nodes(self, method, path, body):
            """Свои узлы: `/api/nodes` как у оркестратора."""
            doc = json.loads(body) if body else {}
            nodes = state.__dict__.setdefault("nodes", [])
            parts = [p for p in path.split("/") if p][2:]
            if not parts and method == "GET":
                return self._send(200, {"object": "nodes", "nodes": nodes, "keys": [],
                                        "share": {"percent": 100.0}, "payouts": False})
            if parts == ["keys"] and method == "POST":
                number = len(nodes) + 1
                node = {"node_id": f"home-{number}", "title": doc.get("label") or "",
                        "key_id": f"k{number}", "online": False, "pending": True,
                        "shared": False, "accepts": {"reviewed": True, "sandbox": False,
                                                     "own": True}, "work": [], "engines": []}
                nodes.append(node)
                key = f"looma_secretkey{number}"
                return self._send(200, {"key_id": node["key_id"], "label": node["title"],
                                        "key": key, "node_id": node["node_id"],
                                        "command": f"docker run -d --gpus all "
                                                   f"gihpee/looma-agent:1.0.0 --key {key} "
                                                   f"--node-id {node['node_id']}"})
            if parts[:1] == ["keys"] and method == "DELETE":
                state.nodes = [n for n in nodes if n["key_id"] != parts[1]]
                return self._send(200, {"revoked": parts[1]})
            node = next((n for n in nodes if n["node_id"] == parts[0]), None)
            if node is None:
                return self._error(404, f"узла {parts[0]!r} у вас нет")
            if method == "PATCH":
                if "shared" in doc or "accepts" in doc:
                    return self._error(403, "делиться узлом с сетью и выбирать, чей код он "
                                            "принимает, решает владелец учётной записи")
                node["title"] = doc.get("title", node["title"])
                return self._send(200, node)
            if method == "DELETE":
                state.nodes = [n for n in nodes if n is not node]
                return self._send(200, {"forgotten": node["node_id"]})
            return self._send(200, node)

        def _run(self, method, path, body):
            """Модель со своим API (`/v1/run/…`) и её задания (`/v1/jobs/…`)."""
            jobs = state.__dict__.setdefault("jobs", {})
            if path.startswith("/v1/jobs/"):
                parts = path.split("/")[3:]
                job = jobs.get(parts[0])
                if job is None:
                    return self._error(404, "задания нет")
                if len(parts) > 1 and parts[1] == "content":
                    return self._send(200, raw=b"RESULT", kind="application/octet-stream")
                if method == "DELETE":
                    job["status"] = "cancelled"
                    return self._send(200, job)
                job["polls"] = job.get("polls", 0) + 1
                if job["polls"] >= 2 and job["status"] == "queued":
                    job.update(status="succeeded", progress=100,
                               result={"status": 200, "bytes": 6, "url": f"/v1/jobs/{job['id']}"
                                       "/content", "content_type": "application/octet-stream"})
                return self._send(200, {k: v for k, v in job.items() if k != "polls"})
            model = "/".join(path.split("/")[3:5])
            rest = "/" + "/".join(path.split("/")[5:])
            state.runs = getattr(state, "runs", []) + [
                (method, model, rest, self.headers.get("Prefer"), body)]
            if self.headers.get("Prefer") == "respond-async":
                job = {"id": f"run_{len(jobs) + 1}", "object": "job", "type": "run",
                       "status": "queued", "progress": None, "error": None, "result": None,
                       "detail": {"model": model, "method": method, "path": rest}}
                jobs[job["id"]] = job
                return self._send(202, job)
            return self._send(200, {"echo": body.decode() if body else "", "path": rest},
                              headers={"X-Looma-Units": "3"})

        def _dispatch(self, method, path, query, body):
            if path == "/api/nodes" or path.startswith("/api/nodes/"):
                return self._nodes(method, path, body)
            if path.startswith("/v1/jobs/cmp_"):
                runs = state.__dict__.setdefault("computes", {})
                run_id = path.split("/")[3]
                item = runs.get(run_id)
                if item is None:
                    return self._error(404, "нет")
                if item.get("comfy"):
                    return self._comfy_job(method, path, item)
                if path.endswith("/content"):
                    out = json.dumps({"output": "ПРИВЕТ"}, ensure_ascii=False).encode()
                    return self._send(200, raw=out, kind="application/json")
                item["polls"] += 1
                if item["polls"] >= 2:
                    item.update(status="succeeded", result={
                        "status": 200, "bytes": 20, "content_type": "application/json",
                        "url": f"/v1/runs/{run_id}/content"})
                else:
                    item["status"] = "running"
                return self._send(200, {k: v for k, v in item.items()
                                        if k not in ("polls", "body")})
            if path.startswith(("/v1/run/", "/v1/jobs/")):
                return self._run(method, path, body)
            if path == "/v1/income":
                return self._send(200, {"object": "income", "period": query.get("period"),
                                        "overall": {"accrued": 12000, "fee": 0, "cost": 300,
                                                    "net": 11700},
                                        "services": [], "compute": {
                                            "models": [{"model": "anna/solver", "calls": 4,
                                                        "accrued": 12000, "cost": 300,
                                                        "net": 11700}],
                                            "engines": [], "nodes": []}, "payouts": False})
            if path.startswith("/api/builds"):
                # Сборки (шаг 5): площадки, авторов; присоединить к модели и отцепить.
                builds = state.__dict__.setdefault("builds", {
                    "looma/vllm": {"ref": "looma/vllm", "kind": "engine", "platform": True,
                                   "author": "looma", "summary": "vLLM", "cards": "4090, A30",
                                   "surcharge": {}, "extensions": [],
                                   "models": ["Qwen/Qwen3-8B"]},
                    "bob/v100": {"ref": "bob/v100", "kind": "engine", "platform": False,
                                 "author": "bob", "summary": "FreeToken на V100",
                                 "cards": "V100", "surcharge": {"price_out": 50},
                                 "extensions": [], "models": [], "version": 3}})
                rest = path[len("/api/builds"):].strip("/")
                if not rest and method == "GET":
                    return self._send(200, {"builds": list(builds.values()), "handle": "anna"})
                if not rest and method == "POST":
                    doc = json.loads(body)
                    if not doc.get("extensions"):
                        return self._error(400, "движок без расширений уже сборка")
                    ref = f"anna/{doc['name']}"
                    builds[ref] = {"ref": ref, "kind": "build", "platform": False,
                                   "author": "anna", "engine": doc["engine"],
                                   "engine_version": None,
                                   "extensions": [e if "@" in e else f"{e}@1"
                                                  for e in doc["extensions"]],
                                   "summary": doc.get("summary") or "",
                                   "cards": doc.get("cards") or "",
                                   "surcharge": doc.get("surcharge") or {}, "models": []}
                    return self._send(200, builds[ref])
                if rest == "attach" and method == "POST":
                    doc = json.loads(body)
                    state.attached = getattr(state, "attached", []) + [doc]
                    if doc.get("own"):
                        return self._send(200, {"id": 41, "label": f"anna/{doc['name']}",
                                                "build": doc["build"], "personal": True})
                    return self._send(200, {"id": 40, "label": f"{doc['model']}#{doc['build']}",
                                            "build": doc["build"]})
                if rest == "detach" and method == "POST":
                    doc = json.loads(body)
                    if doc.get("id") is None:
                        # По имени модели и сборки: так отцепляет тот, кто присоединил
                        # сборку к модели площадки.
                        attached = getattr(state, "attached_by_me", {})
                        row = attached.get((doc.get("model"), doc.get("build")))
                        if row is None:
                            return self._error(404, f"сборки {doc.get('build')} у вас нет")
                        doc = {"id": row}
                    state.detached = getattr(state, "detached", []) + [doc["id"]]
                    return self._send(200, {"id": doc["id"], "removed": True})
                if rest not in builds:
                    return self._error(404, f"сборки {rest} нет в каталоге")
                if method == "PATCH":
                    builds[rest].update(json.loads(body))
                return self._send(200, builds[rest])
            if path == "/api/huggingface" and method == "GET":
                hf = state.__dict__.setdefault("hf", set())
                return self._send(200, {
                    "enabled": getattr(state, "hf_enabled", True),
                    "accounts": [{"name": n, "kind": "user", "confirmed_at": 1} for n in sorted(hf)],
                    "login_url": f"{self.headers.get('Host', '')}/api/auth/huggingface/start"})
            if path.startswith("/api/huggingface/") and method == "DELETE":
                hf = state.__dict__.setdefault("hf", set())
                name = path.rsplit("/", 1)[-1].lower()
                if name not in hf:
                    return self._error(404, f"аккаунт {name} за вами не подтверждён")
                hf.discard(name)
                return self._send(200, {"name": name, "removed": True})
            if path == "/api/me" and method == "PATCH":
                if state.handle:
                    return self._error(409, "имя автора уже задано")
                state.handle = json.loads(body)["handle"]
                return self._send(200, {"id": 1, "handle": state.handle})
            if path == "/api/me":
                return self._send(200, {"id": 1, "email": "author@example.ru", "role": "client",
                                        "project_id": 7, "scopes": ["read", "deploy"]})
            if path == "/api/services" or path.startswith("/api/services/"):
                return self._entries(method, path, body)
            if path == "/api/layers" or path.startswith("/api/layers/"):
                return self._layers(method, path, body)
            if path == "/api/comfyui/extensions":
                return self._send(200, {"extensions": [COMFY_SET]})
            if path == "/api/comfyui/runs" or path.startswith("/api/comfyui/runs/"):
                return self._runs(method, path, query, body)
            if path == "/api/comfyui/editor" and method == "POST":
                return self._send(200, {"url": "https://comfyui.apps.example.ru/"})
            if path == "/api/comfyui/weights" or path.startswith("/api/comfyui/weights/"):
                return self._editor_weights(method, path, body)
            if path == "/api/weights" or path.startswith("/api/weights/"):
                return self._weights(method, path, body)
            if path == "/api/recipes" or path.startswith("/api/recipes/"):
                return self._recipes(method, path, body)
            if path == "/api/market/consents" or path.startswith("/api/market/consents/"):
                consents = state.__dict__.setdefault("consents", {7: {
                    "id": 7, "slug": "curator", "app": "curator", "title": "Куратор рецептов",
                    "rights": [{"name": "catalog.draft", "title": "Заводить черновики"}],
                    "granted_at": 1795600000, "last_used_at": None}})
                if method == "GET":
                    return self._send(200, {"object": "list", "data": list(consents.values())})
                found = path.rsplit("/", 1)[-1]
                if method == "DELETE" and found.isdigit() and int(found) in consents:
                    consents.pop(int(found))
                    return self._send(200, {"revoked": int(found)})
                return self._error(404, "такого доступа нет или он уже отозван")
            if path == "/v1/files" and method == "POST":
                uploads = state.__dict__.setdefault("uploads", [])
                uploads.append(body)
                return self._send(200, {"id": f"file-{len(uploads)}", "object": "file",
                                        "bytes": len(body), "status": "ready"})
            if path == "/v1/runs" and method == "POST":
                doc = json.loads(body)
                if doc.get("engine") in ("looma/comfyui", "comfyui"):
                    return self._comfy_compute(doc)
                if doc.get("engine") != "bob/echo":
                    return self._error(409, f"движок {doc.get('engine')} рецепт в запросе не "
                                            "принимает")
                runs = state.__dict__.setdefault("computes", {})
                run_id = f"cmp_{len(runs) + 1}"
                runs[run_id] = {"id": run_id, "object": "job", "type": "compute",
                                "status": "queued", "progress": None, "created_at": 1,
                                "error": "", "result": None, "polls": 0, "body": doc,
                                "detail": {"engine": "bob/echo", "engine_version": 2,
                                           "recipe_ref": doc.get("recipe_ref")}}
                return self._send(200, {k: v for k, v in runs[run_id].items()
                                        if k not in ("polls", "body")})
            if path == "/v1/jobs" and method == "POST":
                doc = json.loads(body)
                if doc.get("type") != "recipe":
                    return self._error(400, "type: recipe")
                given = doc.get("input") or {}
                model = str(given.get("model") or "")
                ref, _, selector = model.partition("@")
                item = (state.__dict__.get("recipes") or {}).get(ref)
                if item is None or not selector:
                    return self._error(404, f"{model!r} сейчас никто не обслуживает")
                number = item["version"] if selector in ("черновик", "draft") else int(selector)
                runs = state.__dict__.setdefault("computes", {})
                run_id = f"cmp_{len(runs) + 1}"
                runs[run_id] = {"id": run_id, "object": "job", "type": "compute",
                                "status": "queued", "progress": None, "created_at": 1,
                                "error": "", "result": None, "polls": 0, "body": given,
                                "detail": {"engine": item.get("on"), "engine_version": 2,
                                           "recipe_ref": f"{ref}@{number}"}}
                state.drafts = getattr(state, "drafts", []) + [given]
                return self._send(200, {k: v for k, v in runs[run_id].items()
                                        if k not in ("polls", "body")})
            if path == "/v1/runs" and method == "GET":
                runs = state.__dict__.setdefault("computes", {})
                return self._send(200, {"object": "list", "data": [
                    {k: v for k, v in r.items() if k not in ("polls", "body")}
                    for r in runs.values()]})
            if path == "/api/comfyui/inspect":
                graph = (json.loads(body) or {}).get("graph") or {}
                if "nodes" in graph and "links" in graph:
                    return self._error(400, "это граф в формате редактора; нужен API-формат")
                unknown = sorted({n["class_type"] for n in graph.values()
                                  if n["class_type"].startswith("Custom")})
                used = sorted({n["class_type"] for n in graph.values()}
                              & set(COMFY_SET["nodes"]))
                sets = [{**COMFY_SET, "used": used}] if used else []
                return self._send(200, {
                    "comfyui": "0.46.0", "nodes": len(graph), "unknown": unknown,
                    "extensions": sets,
                    "outputs": [{"node": "9", "class_type": "SaveImage", "media": "image"}],
                    "weights": [{"node": "4", "class_type": "CheckpointLoaderSimple",
                                 "field": "ckpt_name", "name": "sdxl.safetensors",
                                 "folder": "checkpoints", "folders": ["checkpoints"]}],
                    "fields": [], "inputs": {"prompt": {"node": "6", "field": "text",
                                                        "type": "text"}},
                    "kind": "image",
                    "draft": {"graph": "workflow_api.json", "output": {"node": "9"},
                              **({"extensions": [COMFY_SET["ref"]]} if used else {}),
                              "inputs": {"prompt": {"node": "6", "field": "text",
                                                    "type": "text"}},
                              "weights": [{"folder": "checkpoints", "repo": "",
                                           "file": "sdxl.safetensors"}]},
                    "problems": ["репозитории весов на HuggingFace называет автор"]
                    + ([f"узлов {', '.join(unknown)} нет в ядре"] if unknown else [])})
            if path == "/api/models/check":
                doc = json.loads(body)
                state.model_checks = getattr(state, "model_checks", []) + [doc]
                if doc.get("engine") == "comfyui":
                    return self._send(200, {
                        "engine": "comfyui", "flags": {"standard": True}, "fits": True,
                        "stages": 1, "nodes_fit": 2, "error": "",
                        "weights": {"gib": 6.5, "files": 1},
                        "model": {"kind": "image", "comfyui": "0.46.0", "weights_gib": 6.5,
                                  "vram_gib": 10.4, "weights": []},
                        "recipe": {"engine": "comfyui", "kind": "image"}})
                if "/" in doc.get("engine", ""):
                    return self._send(200, {"engine": doc["engine"], "model": {}, "flags": {},
                                            "fits": True, "stages": 1, "nodes_fit": 1,
                                            "error": "", "weights": None})
                if "pickle" in doc["repo"]:
                    return self._error(403, "веса лежат только в pickle: нужен safetensors")
                return self._send(200, {"engine": doc.get("engine", "torch"), "model": {},
                                        "flags": {}, "fits": True, "stages": 2, "nodes_fit": 3,
                                        "error": "", "weights": {"repo": doc["repo"], "files": 4,
                                                                 "weights_bytes": 8 * 2 ** 30,
                                                                 "pickles": 0,
                                                                 "remote_code": []}})
            if path == "/v1/adapters":
                return self._send(200, {"object": "list", "data": state.adapters})
            if path == "/v1/models":
                return self._send(200, {"object": "list",
                                        "data": getattr(state, "models", [{"id": "chat-model"}])})
            if path == "/v1/manifests/check":
                # Как у платформы: ошибки — все сразу, модели gpu: — против каталога.
                check = getattr(state, "manifest_check", True)
                if check == "forbidden":
                    return self._error(403, "у ключа нет права manage")
                if not check:
                    return self._error(404, "нет такого пути")
                text = json.loads(body)["manifest"]
                state.checked = getattr(state, "checked", []) + [text]
                if "processes" not in text:
                    return self._send(200, {"ok": False, "warnings": [], "models": [],
                                            "problems": ["processes: хотя бы один процесс"]})
                missing = re.findall(r"model:\s*(missing-[\w-]+)", text)
                return self._send(200, {
                    "ok": True, "problems": [],
                    "warnings": [f"gpu.x.model: {m!r} нет среди доступных моделей: вызов ответит 404"
                                 for m in missing],
                    "models": [{"step": "x", "model": m, "kind": None, "status": "missing"}
                               for m in missing]})
            if path == "/v1/charge":
                state.charges = getattr(state, "charges", []) + [json.loads(body)]
                doc = json.loads(body)
                return self._send(200, {"object": "app.event", "event": doc["event"],
                                        "client": doc["client"], "quantity": doc["quantity"]})
            if path == "/v1/chat/completions":
                doc = json.loads(body)
                if doc.get("build") and doc["build"] not in ("looma/vllm", "bob/v100"):
                    return self._error(404, f"сборки {doc['build']} нет в каталоге")
                state.chat_clients = getattr(state, "chat_clients", []) + [
                    self.headers.get("X-Looma-Client")]
                # Настройку автора зовут полями входа вместо сообщений.
                text = (f"эхо: {doc['messages'][-1]['content']}" if doc.get("messages")
                        else "поля: " + json.dumps(doc.get("input"), ensure_ascii=False))
                state.chats = getattr(state, "chats", []) + [doc]
                if doc.get("stream"):
                    events = b"".join(
                        b"data: " + json.dumps({"choices": [{"delta": {"content": piece}}]},
                                               ensure_ascii=False).encode() + b"\n\n"
                        for piece in (text[:4], text[4:])) + b"data: [DONE]\n\n"
                    return self._send(200, raw=events, kind="text/event-stream")
                return self._send(200, {"choices": [{"message": {"role": "assistant",
                                                                 "content": text}}]})
            if path == "/v1/embeddings":
                doc = json.loads(body)
                state.embeds = getattr(state, "embeds", []) + [doc]
                vectors = [[float(len(text)), 0.5] for text in doc["input"]]
                data = [{"object": "embedding", "index": i,
                         "embedding": base64.b64encode(struct.pack("<2f", *v)).decode()}
                        for i, v in reversed(list(enumerate(vectors)))]
                return self._send(200, {"object": "list", "data": data,
                                        "usage": {"prompt_tokens": 3, "total_tokens": 3}})
            if path == "/v1/rerank":
                doc = json.loads(body)
                state.reranks = getattr(state, "reranks", []) + [doc]
                order = sorted(range(len(doc["documents"])),
                               key=lambda i: -len(doc["documents"][i]))
                results = [{"index": i, "relevance_score": 1.0 / (rank + 1)}
                           for rank, i in enumerate(order)][:doc.get("top_n") or None]
                return self._send(200, {"results": results,
                                        "usage": {"prompt_tokens": 9, "total_tokens": 9}})
            if path in ("/v1/images/generations", "/v1/images/edits"):
                doc = json.loads(body)
                state.images = getattr(state, "images", []) + [(path, doc)]
                state.image_clients = getattr(state, "image_clients", []) + [
                    self.headers.get("X-Looma-Client")]
                return self._send(200, {"data": [{"b64_json": base64.b64encode(PNG).decode()}]
                                        * doc.get("n", 1)})
            if path == "/v1/videos" and method == "POST":
                state.videos = getattr(state, "videos", []) + [
                    (json.loads(body), self.headers.get("X-Looma-Client"))]
                return self._send(200, {"id": "video_1", "object": "video", "status": "queued"})
            if path == "/v1/videos/video_1":
                return self._send(200, {"id": "video_1", "status": "completed", "progress": 100})
            if path == "/v1/videos/video_1/content":
                host = self.headers.get("Host")
                return self._send(302, {}, headers={"Location": f"http://{host}/files/video.mp4"})
            match = re.match(r"^/v1/apps(?:/([^/]+))?(?:/(.*))?$", path)
            if not match:
                return self._error(404, "нет такого пути")
            name, rest = (unquote(match.group(1)) if match.group(1) else None), match.group(2) or ""
            if name is None:
                if method == "GET":
                    return self._send(200, {"object": "list",
                                            "data": [_public(a) for a in state.apps.values()]})
                doc = json.loads(body)
                if state.app(doc["name"]):
                    return self._error(409, f"сервис {doc['name']} уже есть")
                app = {"id": f"app-{len(state.apps) + 1}", "object": "app", "name": doc["name"],
                       "slug": doc["name"], "project_id": 7, "staging_release": None,
                       "prod_release": None, "created_at": int(time.time()), "releases": [],
                       "secrets": {}, "history": []}
                state.apps[app["id"]] = app
                return self._send(201, _public(app))
            app = state.app(name)
            if app is None:
                return self._error(404, f"сервиса {name} нет")
            if rest == "" and method == "GET":
                return self._send(200, _public(app) | {"environments": self._envs(app),
                                                       "deploys": app["history"]})
            if rest == "preview" or rest.startswith("preview/"):
                where = query.get("looma_environment", "prod")
                status = 500 if "/boom" in path else 200
                return self._send(status, raw=f"{where}: {rest[len('preview'):] or '/'}".encode(),
                                  kind="text/plain")
            if rest == "" and method == "DELETE":
                del state.apps[app["id"]]
                return self._send(200, {"id": app["id"], "deleted": True})
            if rest == "releases" and method == "POST":
                number = len(app["releases"]) + 1
                state.archives[(app["name"], number)] = body
                app["releases"].append({"number": number, "status": "building", "polls": 0,
                                        "error": "", "created_at": int(time.time())})
                return self._send(202, {"number": number, "status": "building"})
            if rest == "releases":
                return self._send(200, {"object": "list",
                                        "data": [self._rel(r) for r in reversed(app["releases"])]})
            found = re.match(r"^releases/(\d+)(/log)?$", rest)
            if found:
                r = app["releases"][int(found.group(1)) - 1]
                if found.group(2):
                    return self._send(200, raw=b"step 1\nstep 2\nERROR: pip failed\n",
                                      kind="text/plain")
                r["polls"] += 1
                if r["status"] == "building" and r["polls"] >= 2:
                    if state.fail_build:
                        r.update(status="failed", error="релиз не собрался: код 1")
                    else:
                        r["status"] = "ready"
                        app["staging_release"] = r["number"]
                        app["history"].insert(0, {"environment": "staging", "action": "deploy",
                                                  "release": r["number"]})
                return self._send(200, self._rel(r))
            if rest == "environments":
                return self._send(200, {"object": "list", "data": self._envs(app)})
            if rest == "promote":
                doc = json.loads(body or b"{}")
                app["prod_release"] = doc.get("release") or app["staging_release"]
                app["history"].insert(0, {"environment": "prod", "action": "promote",
                                          "release": app["prod_release"]})
                return self._send(200, _public(app))
            if rest == "rollback":
                if not app["prod_release"] or app["prod_release"] <= 1:
                    return self._error(409, "откатывать некуда")
                app["prod_release"] -= 1
                return self._send(200, _public(app))
            if rest == "stop":
                app["staging_release"] = app["prod_release"] = None
                return self._send(200, _public(app))
            if rest == "processes":
                env = query.get("environment")
                rows = [p for p in self._procs(app) if env in (None, p["environment"])]
                return self._send(200, {"object": "list", "data": rows})
            found = re.match(r"^processes/([^/]+)/(logs|restart)$", rest)
            if found:
                if found.group(2) == "logs":
                    state.log_reads = getattr(state, "log_reads", 0) + 1
                    lines = [f"строка {i}" for i in range(1, 2 + state.log_reads)]
                    return self._send(200, raw=("\n".join(lines) + "\n").encode(),
                                      kind="text/plain")
                env = query.get("environment", "prod")
                rows = [p for p in self._procs(app) if p["environment"] == env
                        and p["process"] == found.group(1)]
                if not rows:
                    return self._error(404, f"у сервиса {app['name']} на {env} нет "
                                            f"запущенного процесса {found.group(1)}")
                return self._send(200, {"object": "list", "data": rows})
            if rest == "secrets" and method == "PUT":
                for k, v in json.loads(body).items():
                    if v is None:
                        app["secrets"].pop(k, None)
                    else:
                        app["secrets"][k] = v
                return self._send(200, {"object": "list", "data": self._secrets(app)})
            if rest == "secrets":
                return self._send(200, {"object": "list", "data": self._secrets(app)})
            if rest == "dev" and method == "POST":
                state.dev_texts.append(json.loads(body)["manifest"])
                models = ["chat-model"]
                return self._send(200, {"object": "app.dev", "app": app["name"],
                                        "app_id": app["id"], "token": DEV_TOKEN,
                                        "expires_at": int(time.time()) + 3600, "models": models,
                                        "quota": {"daily_calls": 200, "used_today": 3},
                                        "manifest": state.dev_manifest,
                                        "dockerfile": state.dev_dockerfile})
            if rest == "stats":
                return self._send(200, {
                    "object": "app.stats", "app": app["name"], "days": int(query.get("days", 30)),
                    "totals": {"requests": 6, "clients": 2, "new_clients": 1, "active_clients": 2,
                               "events": 3, "model_calls": 2, "tokens_in": 1000, "tokens_out": 500,
                               "images": 2, "video_seconds": 0, "cost": 30, "currency": "RUB",
                               "unpriced": ["Qwen-Image-2.1"], "dev_model_calls": 3},
                    "channels": {"web": 3, "api": 1, "mcp": 1, "telegram": 1},
                    "events": [{"name": "answer", "title": "Ответ", "quantity": 3, "clients": 2}],
                    "models": [{"model": "chat", "calls": 1, "tokens_in": 1000, "tokens_out": 500,
                                "images": 0, "video_seconds": 0, "cost": 30},
                               {"model": "Qwen-Image-2.1", "calls": 1, "tokens_in": 0,
                                "tokens_out": 0, "images": 2, "video_seconds": 0, "cost": None}],
                    "top_clients": [{"client": "cl_bob", "events": 2, "model_calls": 1}],
                    "daily": []})
            if rest == "listing":
                listing = app.setdefault("listing", {"object": "app.listing", "id": "lst-1",
                                                     "app": app["name"], "state": "none",
                                                     "live_version": None, "pending": None,
                                                     "url": None, "reason": "", "versions": []})
                if method == "POST":
                    if not app["prod_release"]:
                        return self._error(409, "на prod ничего нет: `looma promote`")
                    number = len(listing["versions"]) + 1
                    listing["versions"].insert(0, {"number": number, "status": "pending",
                                                   "reason": ""})
                    listing.update(state="listed", pending=number)
                elif method == "DELETE":
                    listing.update(state="unlisted", pending=None)
                return self._send(200, listing)
            if rest == "dev" and method == "DELETE":
                return self._send(200, {"object": "app.dev", "app": app["name"], "revoked": 2})
            return self._error(404, "нет такого пути")

        @staticmethod
        def _rel(r):
            return {k: r[k] for k in ("number", "status", "error", "created_at")}

        @staticmethod
        def _secrets(app):
            return [{"name": k, "updated_at": int(time.time())} for k in sorted(app["secrets"])]

        @staticmethod
        def _procs(app):
            out = []
            if app["prod_release"]:
                out.append({"environment": "prod", "process": "web", "kind": "web",
                            "instance": 0, "release": app["prod_release"], "state": "running",
                            "restarts": 0, "last_exit": ""})
            return out

        def _recipes(self, method, path, body):
            """Рецепты: `/api/recipes` как у оркестратора. Открытый рецепт Боба
            есть всегда; открыть свой авторам (`open`) и опубликовать для вызовов
            (`publish`) — проверка площадки (pending). Рецепт-настройку зовут по
            имени: `call` с надбавкой и публикацией."""
            mine = state.__dict__.setdefault("recipes", {})
            bob = {"ref": "bob/tone", "name": "tone", "author": "bob", "kind": "preset",
                   "on": "chat-model", "base": "chat-model", "base_kind": "text",
                   "preset": {"system": "Громко"},
                   "summary": "Громкий тон", "visibility": "public", "status": "approved",
                   "version": 1, "mine": False, "models": [], "used_by": 3,
                   "call": {"label": "bob/tone", "callable": True, "price": {},
                            "public": True, "units": ["price_in", "price_out"]}}

            def call_of(item, **more):
                graph = item["kind"] == "graph"
                return {"label": item["ref"], "callable": item["kind"] in ("preset", "graph"),
                        "price": {}, "public": False,
                        "units": ["price_call"] if graph else ["price_in", "price_out"],
                        "kind": "image" if graph else item.get("base_kind") or "",
                        "review": "", "review_note": "", "live_version": item["version"],
                        "pending_version": None, **(item.get("call") or {}), **more}
            parts = [p for p in path.split("/") if p][2:]
            ref = "/".join(parts[:2])
            tail = parts[2] if len(parts) > 2 else ""
            doc = json.loads(body) if body else {}
            if not parts:
                if method == "GET":
                    return self._send(200, {"mine": list(mine.values()), "open": [bob],
                                            "handle": state.handle})
                if not state.handle:
                    return self._error(409, "сначала задайте имя автора")
                full = f"{state.handle}/{doc['name']}"
                before = mine.get(full)
                content = (doc.get("preset") if doc.get("kind") == "preset"
                           else doc.get("graph") if doc.get("kind") == "graph"
                           else doc.get("fields"))
                same = before and (before.get("preset") if before["kind"] == "preset"
                                   else before.get("fields")) == content
                mine[full] = {**(before or {}), "ref": full, "name": doc["name"],
                              "author": state.handle, "kind": doc.get("kind"),
                              "on": doc.get("base") or doc.get("engine") or (
                                  "comfyui" if doc.get("kind") == "graph" else None),
                              **({"output": {"node": "9"}} if "output:" in str(
                                  doc.get("description") or "") else {}),
                              "base_kind": "text" if doc.get("base") else None,
                              doc.get("kind"): content, "summary": doc.get("summary", ""),
                              # Граф на своей сборке и своих узлах (шаг 5).
                              **{k: doc[k] for k in ("build", "own")
                                 if doc.get(k) and doc.get("kind") == "graph"},
                              "visibility": (before or {}).get("visibility", "private"),
                              "status": "draft", "mine": True, "models": [], "used_by": 0,
                              "version": (before["version"] if same else before["version"] + 1)
                              if before else 1}
                item = mine[full]
                public = (item.get("call") or {}).get("public")
                item["call"] = call_of(item, **({"price": doc["price"]} if "price" in doc
                                                else {}),
                                       **({} if public else {"live_version": item["version"]}))
                return self._send(200, mine[full])
            if ref == "bob/tone":
                if tail == "copy":
                    full = f"{state.handle}/{doc.get('name') or 'tone'}"
                    mine[full] = {**bob, "ref": full, "author": state.handle, "mine": True,
                                  "visibility": "private", "status": "draft",
                                  "based_on": {"ref": "bob/tone", "version": 1}}
                    mine[full]["call"] = call_of(mine[full], public=False, label=full)
                    return self._send(200, mine[full])
                return self._send(200, bob)
            item = mine.get(ref)
            if item is None:
                return self._error(404, f"рецепта {ref} у вас нет")
            if tail == "open":
                item["status"] = "pending"
            elif tail == "close":
                item.update(visibility="private", status="draft")
            elif tail == "publish":
                if item["kind"] == "fields":
                    return self._error(409, f"{ref} — рецепт вида {item['kind']}: его публикуют "
                                            "моделью из него")
                item["call"] = call_of(item, review="pending",
                                       pending_version=item["version"])
            elif tail == "unpublish":
                item["call"] = call_of(item, public=False, review="", pending_version=None)
            elif method == "PATCH":
                if "price" in doc:
                    item["call"] = call_of(item, price=doc["price"])
                if doc.get("summary"):
                    item["summary"] = doc["summary"]
            elif method == "DELETE":
                mine.pop(ref)
                return self._send(200, {"ref": ref, "removed": True, "used_by": 0})
            return self._send(200, {**item, "versions": [
                {"number": item["version"], "status": item["status"], "note": "",
                 "created_at": 1}]})

        def _weights(self, method, path, body):
            """Записи весов: `/api/weights` как у оркестратора. Коммит — `c…`,
            названный коммит берётся как есть; файл не в safetensors — отказ."""
            records = state.__dict__.setdefault("weights", {})
            ref = path[len("/api/weights/"):] if path.startswith("/api/weights/") else ""
            if method == "GET" and ref == "choices":
                return self._send(200, {"weights": [w for w in records.values() if w["whole"]]})
            if method == "GET" and not ref:
                return self._send(200, {
                    "mine": [w for w in records.values() if w.get("mine")], "open": [
                        {"ref": "bob/whisper", "name": "whisper", "author": "bob",
                         "repo": "bob/whisper-ru", "whole": True, "files": [], "bytes": 2 ** 30,
                         "used_by": 2, "version": 1, "revision": "b" * 40,
                         "visibility": "public", "mine": False},
                        *[w for w in records.values() if not w.get("mine")]],
                    "adapters": [], "limit": 100, "max_gib": 100, "handle": state.handle})
            if method == "POST" and not "/".join(
                    str(json.loads(body).get("ref") or "").split("/")[2:]):
                # Репозиторий целиком: одна общая запись по адресу (шаг 4).
                doc = json.loads(body)
                full = "/".join(str(doc.get("ref") or doc.get("repo")).split("/")[:2])
                owner = full.split("/")[0].lower() in state.__dict__.get("hf", set())
                revision = doc.get("revision") or "c" * 40
                before = records.get(full)
                again = bool(before) and before["revision"] == revision
                version = (before["version"] if again else before["version"] + 1) \
                    if before else 1
                records[full] = {
                    "ref": full, "name": full.split("/")[1], "author": full.split("/")[0],
                    "summary": doc.get("summary", ""), "repo": full, "revision": revision,
                    "whole": True, "address": True, "platform": not owner, "mine": owner,
                    "bytes": 2 ** 30 * 3, "version": version,
                    "files": [{"path": "model.safetensors", "size": 2 ** 30 * 3}],
                    "visibility": "public", "models": [], "used_by": 0, "closed": ""}
                model = state.__dict__.get("models_on", {}).get(full, "")
                return self._send(200, {
                    **records[full], "new_version": not again, "existed": before is not None,
                    "model": model, **({"note": f"имя записи это адрес весов, {full}; имя "
                                                f"{doc['name']} не нужно"}
                                       if doc.get("name") else {})})
            if method == "POST":
                if not state.handle:
                    return self._error(409, "сначала задайте имя автора: записи весов зовутся "
                                            "`автор/веса`")
                doc = json.loads(body)
                parts = str(doc.get("ref") or "").split("/")
                files = "/".join(parts[2:])
                if files and not files.endswith(".safetensors"):
                    return self._error(400, f"файл {files!r}: веса принимаются только в "
                                            "safetensors")
                name = doc.get("name") or parts[1]
                full = f"{state.handle}/{name}"
                revision = doc.get("revision") or "c" * 40
                before = records.get(full)
                again = bool(before) and before["revision"] == revision
                version = (before["version"] if again else before["version"] + 1) \
                    if before else 1
                records[full] = {
                    "ref": full, "name": name, "author": state.handle, "summary": doc.get(
                        "summary", ""), "repo": "/".join(parts[:2]), "revision": revision,
                    "whole": not files, "bytes": 2 ** 30 * 3, "version": version,
                    "files": [{"path": files, "size": 2 ** 27,
                               **({"folder": doc["folder"]} if doc.get("folder") else {})}]
                    if files else [{"path": "model.safetensors", "size": 2 ** 30 * 3}],
                    "visibility": "public" if doc.get("open") else (
                        before or {}).get("visibility", "private"),
                    "mine": True, "models": [], "used_by": 0, "closed": ""}
                return self._send(200, {**records[full], "new_version": not again})
            item = records.get(ref)
            if item is None:
                return self._error(404, f"записи весов {ref} у вас нет")
            if method == "GET":
                return self._send(200, {**item, "versions": [
                    {"number": item["version"], "revision": item["revision"],
                     "bytes": item["bytes"], "status": "approved", "pinned_at": 1}]})
            if method == "PATCH":
                doc = json.loads(body)
                if "open" in doc:
                    item["visibility"] = "public" if doc["open"] else "private"
                return self._send(200, item)
            if method == "DELETE":
                records.pop(ref)
                return self._send(200, {"ref": ref, "removed": True, "used_by": 1})
            return self._error(405, "нет такого метода")

        def _editor_weights(self, method, path, body):
            """Веса редактора: `/api/comfyui/weights` как у оркестратора."""
            mine = state.__dict__.setdefault("editor_weights", {})
            ref = path[len("/api/comfyui/weights/"):] if path.startswith(
                "/api/comfyui/weights/") else ""
            if method == "GET":
                return self._send(200, {"mine": list(mine.values()), "limit": 100,
                                        "platform": [{"folder": "vae", "repo": "looma/vae",
                                                      "file": "sdxl_vae.safetensors",
                                                      "name": "looma/vae/sdxl_vae.safetensors",
                                                      "revision": "c" * 40, "size": 2 ** 28,
                                                      "models": ["comfy-sdxl"]}]})
            if method == "POST":
                doc = json.loads(body)
                parts = str(doc.get("ref") or "").split("/")
                if len(parts) < 3:
                    return self._error(400, "нужен владелец/репозиторий/путь/к/файлу")
                if not str(doc.get("ref")).endswith(".safetensors"):
                    return self._error(400, "файлы весов принимаются только в safetensors")
                again = doc["ref"] in mine
                item = mine.get(doc["ref"]) or {"id": len(mine) + 1}
                item.update(folder=doc.get("folder"), repo="/".join(parts[:2]),
                            file="/".join(parts[2:]), name=doc["ref"],
                            revision=doc.get("revision") or "d" * 40, size=2 ** 30 * 7)
                mine[doc["ref"]] = item
                return self._send(200, {**item, "updated": again})
            if method == "DELETE":
                hit = next((k for k, w in mine.items() if k == ref or str(w["id"]) == ref), None)
                if hit is None:
                    return self._error(404, f"в весах редактора нет {ref!r}")
                return self._send(200, {**mine.pop(hit), "removed": True})
            return self._error(405, "нет такого метода")

        def _comfy_compute(self, doc):
            """`POST /v1/runs` с движком looma/comfyui: проверка как у площадки
            (веса из описания или из весов редактора, файлы, которые грузит граф)."""
            recipe = doc.get("recipe") or {}
            graph = recipe.get("graph") or {}
            files = doc.get("files") or {}
            state.run_requests = getattr(state, "run_requests", []) + [
                {**recipe, "files": files}]
            named = recipe.get("weights")
            if named is None and "repo: " in (recipe.get("description") or ""):
                named = [{"folder": "checkpoints", "repo": "stabilityai/sdxl",
                          "file": "sdxl.safetensors"}]
            editor = named is None
            if editor:
                named = [{**w, "file": w["name"]} for w in
                         state.__dict__.get("editor_weights", {}).values()] + \
                        [{**w, "file": w["file"].rsplit("/", 1)[-1]} for w in
                         state.__dict__.get("editor_weights", {}).values()]
            for node_id, node in graph.items():
                value = (node.get("inputs") or {}).get("ckpt_name")
                if value and not any(w["file"] == value for w in named or []):
                    where = ("такого файла нет ни в ваших записях весов, ни в weights прогона"
                             if editor else "а в weights такого файла нет")
                    return self._error(400, f"узел {node_id} (CheckpointLoaderSimple) грузит "
                                            f"{value!r}, {where}")
                image = (node.get("inputs") or {}).get("image")
                if node.get("class_type") == "LoadImage" and image not in files:
                    return self._error(400, f"узел {node_id} (LoadImage) грузит {image!r}: "
                                            "приложите этот файл к прогону (files)")
            runs = state.__dict__.setdefault("computes", {})
            run_id = f"cmp_{len(runs) + 1:024d}"
            state.__dict__.setdefault("run_graphs", {})[run_id] = graph
            runs[run_id] = {"id": run_id, "object": "job", "type": "compute", "comfy": True,
                            "status": "queued", "progress": None, "created_at": 1,
                            "started_at": None, "finished_at": None, "error": "",
                            "result": None, "polls": 0, "body": doc,
                            "detail": {"engine": "looma/comfyui", "engine_version": 0,
                                       "graph": "sha256:" + "a" * 64}}
            return self._send(200, self._public(runs[run_id]))

        @staticmethod
        def _public(item):
            return {k: v for k, v in item.items() if k not in ("polls", "body", "comfy")}

        def _comfy_job(self, method, path, item):
            """Прогон графа как задание: в очереди, узел и шаг, готов с файлами."""
            parts = path.split("/")[3:]
            if method == "DELETE":
                item.update(status="cancelled", error="снято клиентом")
                return self._send(200, self._public(item))
            if parts[1:] == ["content"]:
                out = json.dumps({"id": item["id"], "ui": {"14": {"text": ["готово"]}}},
                                 ensure_ascii=False).encode()
                return self._send(200, raw=out, kind="application/json")
            if len(parts) == 3 and parts[1] == "outputs":
                return self._send(302, raw=b"", headers={
                    "Location": f"http://127.0.0.1:{self.server.server_address[1]}/files/"
                                f"{parts[0]}_{parts[2]}.png"})
            if item["status"] in ("queued", "running"):
                item["polls"] += 1
                if item["polls"] == 2:
                    item.update(status="running", started_at=10, progress=40,
                                state={"status": "in_progress",
                                       "at": {"node": "3", "value": 5, "max": 20}})
                elif item["polls"] >= 3:
                    item.pop("state", None)
                    item.update(status="succeeded", progress=100, finished_at=14, result={
                        "status": 200, "content_type": "application/json", "bytes": 60,
                        "url": f"/v1/runs/{item['id']}/content", "outputs": [
                            {"index": 0, "node": "9", "filename": "ComfyUI_0.png",
                             "content_type": "image/png", "bytes": 2048, "type": "output",
                             "url": f"/v1/runs/{item['id']}/outputs/0"},
                            {"index": 1, "node": "15", "filename": "prev.png",
                             "content_type": "image/png", "bytes": 1024, "type": "temp",
                             "url": f"/v1/runs/{item['id']}/outputs/1"}]})
            return self._send(200, self._public(item))

        def _runs(self, method, path, query, body):
            """Прогоны графа без модели: `/api/comfyui/runs` как у оркестратора.
            Прогон идёт на первом опросе и готов на втором."""
            runs = state.__dict__.setdefault("runs", {})
            parts = [p for p in path.split("/") if p][3:]
            if parts and parts[0].startswith("cmp_") and parts[1:] == ["graph"]:
                found = state.__dict__.get("run_graphs", {}).get(parts[0])
                return self._send(200, found) if found else self._error(404, "нет")
            if not parts and method == "POST":
                doc = json.loads(body)
                graph = doc.get("graph") or {}
                state.run_requests = getattr(state, "run_requests", []) + [doc]
                named = doc.get("weights")
                if named is None and "repo: " in (doc.get("description") or ""):
                    named = [{"folder": "checkpoints", "repo": "stabilityai/sdxl",
                              "file": "sdxl.safetensors"}]
                # Веса не названы — загрузчики берут файлы из весов редактора.
                editor = named is None
                if editor:
                    named = [{**w, "file": w["name"]} for w in
                             state.__dict__.get("editor_weights", {}).values()] + \
                            [{**w, "file": w["file"].rsplit("/", 1)[-1]} for w in
                             state.__dict__.get("editor_weights", {}).values()]
                for node_id, node in graph.items():
                    value = (node.get("inputs") or {}).get("ckpt_name")
                    if value and not any(w["file"] == value for w in named or []):
                        where = ("такого файла нет ни в весах редактора, ни в weights прогона"
                                 if editor else "а в weights такого файла нет")
                        return self._error(400, f"узел {node_id} (CheckpointLoaderSimple) грузит "
                                                f"{value!r}, {where}")
                    image = (node.get("inputs") or {}).get("image")
                    if node.get("class_type") == "LoadImage" and image not in (doc.get("files")
                                                                               or {}):
                        return self._error(400, f"узел {node_id} (LoadImage) грузит {image!r}: "
                                                "приложите этот файл к прогону (files)")
                run_id = f"run_{len(runs) + 1:024d}"
                state.__dict__.setdefault("run_graphs", {})[run_id] = graph
                runs[run_id] = {"id": run_id, "object": "run", "status": "queued",
                                "progress": 0, "stage": "queue", "polls": 0,
                                "graph": "sha256:" + "a" * 64}
                return self._send(200, {k: v for k, v in runs[run_id].items() if k != "polls"})
            if not parts and method == "GET":
                return self._send(200, {"runs": [{k: v for k, v in r.items() if k != "polls"}
                                                 for r in runs.values()]})
            run = runs.get(parts[0])
            if run is None:
                return self._error(404, "нет такого задания")
            if parts[1:] == ["graph"]:
                return self._send(200, state.run_graphs[parts[0]])
            if parts[1:] == ["cancel"]:
                run.update(status="cancelled", stage="cancelled", error={"message": "снято"})
            elif len(parts) == 3 and parts[1] == "outputs":
                return self._send(302, raw=b"", headers={
                    "Location": f"http://127.0.0.1:{self.server.server_address[1]}/files/"
                                f"{parts[0]}_{parts[2]}.png"})
            elif run["status"] not in ("completed", "cancelled", "failed"):
                run["polls"] += 1
                if run["polls"] == 1:
                    pass
                elif run["polls"] == 2:
                    # Как на площадке: прогон ещё ждёт, а стадия раздачи уже другая.
                    run.update(stage="dispatch")
                elif run["polls"] == 3:
                    run.update(status="in_progress", stage="running", progress=40,
                               at={"node": "3", "value": 5, "max": 20, "done": 2})
                else:
                    run.pop("at", None)
                    run.update(status="completed", stage="completed", progress=100,
                               timings={"total_s": 4.0},
                               outputs=[{"index": 0, "node": "9", "filename": "ComfyUI_0.png",
                                         "content_type": "image/png", "bytes": 2048,
                                         "type": "output"},
                                        {"index": 1, "node": "15", "filename": "prev.png",
                                         "content_type": "image/png", "bytes": 1024,
                                         "type": "temp"}],
                               ui={"14": {"text": ["готово"]}})
            return self._send(200, {k: v for k, v in run.items() if k != "polls"})

        def _envs(self, app):
            return [{"environment": env, "release": app[f"{env}_release"],
                     "state": "ok" if app[f"{env}_release"] else "stopped",
                     "url": f"https://{app['slug']}{'' if env == 'prod' else '-staging'}"
                            ".apps.example.ru/",
                     "processes": [p for p in self._procs(app) if p["environment"] == env]}
                    for env in ("prod", "staging")]

        def do_GET(self):
            self._route("GET")

        def do_POST(self):
            self._route("POST")

        def do_PUT(self):
            self._route("PUT")

        def do_DELETE(self):
            self._route("DELETE")

        def do_PATCH(self):
            self._route("PATCH")

    return Handler


def start():
    state = State()
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(state))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, state


def archive_names(data: bytes):
    with tarfile.open(fileobj=io.BytesIO(data)) as handle:
        return sorted(handle.getnames())
