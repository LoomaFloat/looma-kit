"""HTTP до API Looma Float на одной стандартной библиотеке.

Ответ с ошибкой — исключение `LoomaError` с текстом сервера: API отвечает
по-русски и по делу («откатывать некуда», «нужно право 'deploy'»), и
показывать его автору лучше любого своего пересказа.

При чтении 429 — подождать `Retry-After` и повторить (до трёх раз): лимит запросов —
нормальное состояние, а не ошибка программы. Обрыв связи повторяется у
чтений; у записей — только когда соединение не установилось (отказ, DNS,
TLS-рукопожатие): тогда запрос до сервера точно не дошёл, а повторить
дошедшую запись — значит, может быть, сделать её дважды.
"""

from __future__ import annotations

import json
import socket
import time
import urllib.error
import urllib.request
from typing import Dict, Optional, Tuple

from loomafloat import __version__  # noqa: E402 — номер задан до импорта модулей

#: Площадка узнаёт по нему выпуск kit: старому подсказывает обновиться.
USER_AGENT = f"loomafloat/{__version__}"
RETRIES_429 = 3
RETRIES_NETWORK = 3


class LoomaError(RuntimeError):
    """Отказ API: код и причина словами."""

    def __init__(self, status: int, message: str, kind: str = "") -> None:
        super().__init__(f"{status}: {message}" if status else message)
        self.status = status
        self.message = message
        #: Тип ошибки API (`error.type`): `authorization_pending`, `rate_limit_exceeded`, …
        self.kind = kind


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_DIRECT = urllib.request.build_opener(_NoRedirect())


def _kind(body: bytes) -> str:
    try:
        error = json.loads(body).get("error")
    except (ValueError, AttributeError):
        return ""
    return str(error.get("type") or "") if isinstance(error, dict) else ""


def _reason(body: bytes, status: int) -> str:
    try:
        doc = json.loads(body)
    except ValueError:
        text = body.decode(errors="replace").strip()
        return text[:500] or f"HTTP {status}"
    error = doc.get("error") if isinstance(doc, dict) else None
    if isinstance(error, dict):
        return str(error.get("message") or error)
    if isinstance(doc, dict) and doc.get("detail"):
        return str(doc["detail"])
    return str(error or doc)[:500]


def _not_sent(exc: Exception) -> bool:
    """Соединение не установилось — запрос сервер не видел."""
    reason = getattr(exc, "reason", None)
    if not isinstance(exc, urllib.error.URLError) or reason is None:
        return False
    return (isinstance(reason, (ConnectionRefusedError, socket.gaierror))
            or "handshake" in str(reason).lower())


#: Ключ человека у сервиса: шлюз кладёт его в запрос к сервису, сервис
#: отдаёт API вместе со своим токеном.
ACCOUNT_KEY_HEADER = "X-Looma-Account-Key"


class Bearer(str):
    """Токен для `Authorization` и при нём ключ человека (`person`): сервис
    действует в каталоге человека своим токеном вместе с ключом из запроса."""

    def __new__(cls, token: str, person: str = "") -> "Bearer":
        made = super().__new__(cls, token)
        made.person = person
        return made


def _auth(key: str) -> Dict[str, str]:
    out = {"Authorization": f"Bearer {key}"} if key else {}
    person = getattr(key, "person", "")
    if person:
        out[ACCOUNT_KEY_HEADER] = person
    return out


def request(method: str, url: str, *, key: str = "", body: Optional[bytes] = None,
            headers: Optional[Dict[str, str]] = None, timeout: float = 60.0,
            follow: bool = True) -> Tuple[int, Dict[str, str], bytes]:
    """(код, заголовки, тело). 4xx/5xx — LoomaError; 3xx без `follow` —
    ответ как есть (ссылка на файл — в Location)."""
    outgoing = {"User-Agent": USER_AGENT, **(headers or {}), **_auth(key)}
    reading = method.upper() in ("GET", "HEAD")
    attempt = 0
    while True:
        attempt += 1
        call = urllib.request.Request(url, data=body, method=method.upper(), headers=outgoing)
        # При выдаче файла переход обрабатывает download без заголовков авторизации.
        opener = (urllib.request.build_opener(_NoRedirect()) if key or headers
                  else urllib.request.build_opener()) if follow else _DIRECT
        try:
            with opener.open(call, timeout=timeout) as answer:
                return answer.status, dict(answer.headers), answer.read()
        except urllib.error.HTTPError as exc:
            data = exc.read() or b""
            if not follow and 300 <= exc.code < 400:
                return exc.code, dict(exc.headers or {}), data
            if reading and exc.code == 429 and attempt <= RETRIES_429:
                try:
                    delay = float((exc.headers or {}).get("Retry-After") or 2)
                except (ValueError, TypeError):
                    delay = 2
                time.sleep(min(60.0, max(0.0, delay)))
                continue
            raise LoomaError(exc.code, _reason(data, exc.code), _kind(data)) from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            if (reading or _not_sent(exc)) and attempt <= RETRIES_NETWORK:
                time.sleep(2 * attempt)
                continue
            reason = getattr(exc, "reason", exc)
            raise LoomaError(0, f"нет связи с {url.split('/')[2]}: {reason}") from None


def open_stream(method: str, url: str, *, key: str = "", body: Optional[bytes] = None,
                headers: Optional[Dict[str, str]] = None, timeout: float = 600.0):
    """Ответ, который читают по мере прихода (SSE чата). Отказ — LoomaError
    до первого байта."""
    outgoing = {"User-Agent": USER_AGENT, **(headers or {}), **_auth(key)}
    call = urllib.request.Request(url, data=body, method=method.upper(), headers=outgoing)
    try:
        return _DIRECT.open(call, timeout=timeout)
    except urllib.error.HTTPError as exc:
        raise LoomaError(exc.code, _reason(exc.read() or b"", exc.code)) from None
    except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
        raise LoomaError(0, f"нет связи с {url.split('/')[2]}: "
                            f"{getattr(exc, 'reason', exc)}") from None


def get_json(url: str, *, key: str = "", timeout: float = 60.0):
    _status, _head, body = request("GET", url, key=key, timeout=timeout)
    return json.loads(body) if body else None


def chat_events(answer):
    """Read an OpenAI event stream once, requiring its completion marker."""
    fields = []
    for raw in answer:
        line = raw.rstrip(b"\r\n")
        if line:
            event, _, value = line.partition(b":")
            if event == b"event" and value.strip() == b"error":
                raise LoomaError(502, "ошибка потока генерации")
            if event == b"data":
                fields.append(value.lstrip(b" "))
            continue
        if not fields:
            continue
        data = b"\n".join(fields).strip()
        fields.clear()
        if data == b"[DONE]":
            return
        try:
            doc = json.loads(data)
            if "error" in doc:
                error = doc["error"]
                raise LoomaError(502, str(error.get("message") or error)
                                 if isinstance(error, dict) else str(error))
            if not isinstance(doc, dict):
                raise ValueError()
            for choice in doc.get("choices") or []:
                if not isinstance(choice, dict) or not isinstance(choice.get("delta") or {}, dict):
                    raise ValueError()
            yield doc
        except (ValueError, AttributeError, TypeError, RecursionError) as exc:
            raise LoomaError(502, "не удалось прочитать событие генерации") from exc
    raise LoomaError(502, "поток оборвался до [DONE]")


def _chat_response(body):
    """A published method can require streaming even for a non-streaming client."""
    result = {"object": "chat.completion"}
    choices = {}
    for doc in chat_events(body.splitlines(keepends=True)):
        for field in ("id", "model", "created", "usage", "system_fingerprint"):
            if doc.get(field) is not None:
                result[field] = doc[field]
        for chunk in doc.get("choices") or ():
            index = chunk.get("index", 0)
            item = choices.setdefault(index, {"index": index, "message": {"role": "assistant", "content": ""}})
            message = item["message"]
            if chunk.get("finish_reason"):
                item["finish_reason"] = chunk["finish_reason"]
            for key, value in (chunk.get("delta") or {}).items():
                if value is None:
                    continue
                if key == "tool_calls":
                    calls = message.setdefault("tool_calls", {})
                    for piece in value:
                        call = calls.setdefault(piece.get("index", 0), {"function": {}})
                        for field in ("type", "id"):
                            if piece.get(field):
                                call[field] = piece[field]
                        for field, part in (piece.get("function") or {}).items():
                            call["function"][field] = call["function"].get(field, "") + part
                elif key != "role" and isinstance(value, str):
                    message[key] = message.get(key, "") + value
                else:
                    message[key] = value
    if not choices:
        raise LoomaError(502, "пустой ответ генерации")
    for item in choices.values():
        message = item["message"]
        if "tool_calls" in message:
            message["tool_calls"] = [v for _, v in sorted(message["tool_calls"].items())]
    result["choices"] = [v for _, v in sorted(choices.items())]
    return result


def send_json(method: str, url: str, payload=None, *, key: str = "", timeout: float = 60.0,
              headers: Optional[Dict[str, str]] = None):
    data = json.dumps(payload if payload is not None else {}).encode()
    _status, _head, body = request(method, url, key=key, body=data, timeout=timeout,
                                   headers={"Content-Type": "application/json", **(headers or {})})
    if url.partition("?")[0].endswith("/chat/completions"):
        mime = next((value for name, value in _head.items() if name.lower() == "content-type"), "")
        if mime.lower().split(";")[0].strip() == "text/event-stream":
            return _chat_response(body)
    return json.loads(body) if body else None


__all__ = ["ACCOUNT_KEY_HEADER", "Bearer", "LoomaError", "get_json", "open_stream", "request",
           "send_json"]
