"""Куратор методов. По согласию показывает модели и готовит файл нового сервиса."""
import json
import html
import os
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

from loomafloat import Looma, LoomaError, consent_url, person_of

#: Модель каталога, для метода: она должна быть в каталоге площадки.
BASE = os.environ.get("CURATOR_BASE", "nvidia/Qwen3.8-Flash-Next-NVFP4")
looma = Looma()

STYLE = """
 body{font:16px/1.5 system-ui,sans-serif;margin:0;background:#f6f7f7;color:#152022}
 main{max-width:640px;margin:0 auto;padding:24px 16px}
 h1{font-size:28px;line-height:1.2;margin:0 0 8px}
 p{margin:0 0 16px}.muted{color:#5b6b6e;font-size:14px}
 .card{background:#fff;border:1px solid #dde3e4;border-radius:12px;padding:16px;margin:16px 0}
 label{display:block;font-weight:600;margin:12px 0 4px}
 input,textarea{width:100%;box-sizing:border-box;font:inherit;padding:10px;border-radius:8px;border:1px solid #c6cfd1}
 textarea{min-height:120px;resize:vertical}
 .btn{display:inline-block;font:inherit;padding:10px 18px;border-radius:10px;border:0;background:#0b7f91;
      color:#fff;text-decoration:none;cursor:pointer;margin-top:16px}
 .ok{border-color:#9fd3b4;background:#f1faf4}.bad{border-color:#efb4ad;background:#fdf3f2}
 ul{padding-left:20px;margin:0}code{font-size:14px}
"""


def page(body: str) -> bytes:
    return (f'<!doctype html><html lang="ru"><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">'
            f"<title>Куратор методов · Looma Float</title><style>{STYLE}</style>"
            f"<main><h1>Куратор методов</h1>{body}</main></html>").encode()


def consent_block() -> str:
    return ("<p>Право catalog.draft позволяет читать и менять черновики моделей и весов. "
            "Куратор только читает список ваших моделей.</p>"
            f'<a class="btn" href="{html.escape(consent_url("/"))}">Разрешить доступ</a>')


def form_block(mine):
    refs = ", ".join(html.escape(r["label"]) for r in mine)
    return (f"<p>Ваши модели · {refs or 'пусто'}</p>"
            '<form method="post" action="save"><label>Имя сервиса<input name="name" required></label>'
            '<label>Системный промпт<textarea name="system" required></textarea></label>'
            '<button>Скачать looma.yaml</button></form>')


def made_here(person):
    return looma.for_person(person).entries.list()


class Handler(BaseHTTPRequestHandler):
    def _send(self, status: int, body: bytes, kind: str = "text/html; charset=utf-8") -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            return self._send(200, b"ok", "text/plain")
        if self.path.split("?")[0] != "/":
            return self._send(404, page("<p>Такой страницы нет.</p>"))
        person = person_of(self.headers)
        if not person:
            return self._send(200, page(consent_block()))
        try:
            mine = made_here(person)
        except LoomaError as exc:
            if exc.kind == "consent_required":  # отозвали доступ или ключ истёк
                return self._send(200, page(consent_block()))
            return self._send(502, page(f'<div class="card bad">{html.escape(exc.message)}</div>'))
        return self._send(200, page(form_block(mine)))

    def do_POST(self):
        if self.path != "/save":
            return self._send(404, page("<p>Такой страницы нет.</p>"))
        person = person_of(self.headers)
        if not person:
            return self._send(200, page(consent_block()))
        length = min(int(self.headers.get("Content-Length") or 0), 64 * 1024)
        form = {k: v[-1] for k, v in parse_qs(self.rfile.read(length).decode()).items()}
        name = form.get("name", "").strip().lower()
        system = form.get("system", "").strip()
        if (not re.fullmatch(r"[a-z][a-z0-9-]{0,39}", name)
                or name.endswith(("-", "-staging")) or not system):
            return self._send(400, page("<p>Проверьте имя и промпт</p>"))
        spec = {"name": name, "gpu": {"main": {"model": BASE}}, "methods": {"chat": {
            "version": 1, "access": "private", "target": {"gpu": "main", "protocol": "text"},
            "input": {"question": "string"}, "body": {"messages": [
                {"role": "system", "content": system[:4000]},
                {"role": "user", "content": {"$input": "question"}}]}}}}
        # JSON является допустимым YAML и корректно экранирует пользовательский текст.
        data = json.dumps(spec, ensure_ascii=False, indent=2).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/yaml")
        self.send_header("Content-Disposition", 'attachment; filename="looma.yaml"')
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
