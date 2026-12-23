"""Общий путь SDK, CLI и MCP к методу сервиса."""

import json

from loomafloat import client, mcp


def test_method_sdk_and_mcp(monkeypatch):
    seen = []
    def request(method, url, *, key, body, headers, timeout):
        seen.append((method, url, body, headers))
        return 200, {"Content-Type": "application/json"}, b'{"ok": true}'
    monkeypatch.setattr(client, "request", request)
    api = client.Looma(api_url="https://example.test", key="test")
    assert api.method("s", "op", 1, b"raw", content_type="application/octet-stream",
                      retry_key="key").json() == {"ok": True}
    assert seen[-1][2:] == (b"raw", {"Content-Type": "application/octet-stream", "Idempotency-Key": "key"})
    server = mcp.Server(looma=api)
    assert server.looma_method("s", "op", 1, {"text": "x"}, "staging")["status"] == 200
    assert seen[-1][1].endswith("/v1/methods/s/op/1?environment=staging")
    assert json.loads(seen[-1][2]) == {"text": "x"}
    assert "X-Looma-Max-Price" not in seen[-1][3]
    server.looma_method("s", "op", 1, max_price=100)
    assert seen[-1][3]["X-Looma-Max-Price"] == "100"


def test_method_template_and_retry_key(tmp_path):
    from loomafloat import cli, ops
    made = ops.init(tmp_path / "demo", "method")
    assert set(made["files"]) == {"README.md", "looma.yaml", "options.json"}
    text = (tmp_path / "demo" / "looma.yaml").read_text()
    assert "name: demo" in text and "processes:" not in text
    args = cli.parser().parse_args(["method", "demo", "solve", "1", "--retry-key", "route1"])
    assert args.retry_key == "route1" and args.max_price == 0
    assert cli.parser().parse_args(["method", "demo", "solve", "1", "--max-price", "25"]).max_price == 25


def test_method_async_same_client_and_content(monkeypatch, tmp_path):
    from loomafloat import cli

    op = "method-" + "7" * 32
    path = "/v1/jobs/" + op
    calls = []
    def request(method, url, **kwargs):
        calls.append((method, url))
        if url == "https://objects.test/file":
            assert "key" not in kwargs and "headers" not in kwargs
            return 200, {}, b"\x00\xffresult"
        assert kwargs["key"] == "project-key"
        assert kwargs["headers"]["X-Looma-Client"] == "user-ref"
        doc = {"id": op, "object": "job", "type": "method"}
        if method == "POST":
            return 202, {"Content-Type": "application/json", "Location": path,
                         "X-Looma-Operation": op}, json.dumps(dict(doc, status="queued")).encode()
        if url.endswith("/content"):
            assert url.endswith(path + "/content") and kwargs["follow"] is False
            return 302, {"Location": "https://objects.test/file"}, b""
        assert url.endswith(path)
        doc.update(status="cancelled" if method == "DELETE" else "succeeded",
                   http_status=200, has_result=method == "GET")
        return 200, {}, json.dumps(doc).encode()

    monkeypatch.setattr(client, "request", request)
    api = client.Looma(api_url="https://example.test", key="project-key").for_client("user-ref")
    server = mcp.Server(looma=api)
    queued = server.looma_method("demo", "solve", 1, {"x": 1})
    assert queued["job"]["id"] == op and op in queued["next"]
    dest = tmp_path / "answer.bin"
    assert server.looma_job(op, out=str(dest))["saved"] == str(dest.resolve())
    assert dest.read_bytes() == b"\x00\xffresult"
    monkeypatch.setattr(cli, "_looma", lambda args: api)
    args = cli.parser().parse_args(["job", op, "--wait", "--out", str(tmp_path / "cli.bin")])
    cli.cmd_job(args)
    assert (tmp_path / "cli.bin").read_bytes() == dest.read_bytes()
    assert api.job(op).cancel().status == "cancelled"
    assert sum(method == "POST" for method, url in calls) == 1


def test_method_job_is_not_an_arbitrary_202():
    op = "method-123"
    headers = {"X-Looma-Operation": op, "Location": "/v1/jobs/" + op}
    assert client.Answer(202, headers, b"").job_id == op
    assert client.Answer(200, headers, b"").job_id is None
    headers["Location"] = "/v1/jobs/method-other"
    assert client.Answer(202, headers, b"").job_id is None


def test_missing_method_content_and_interrupted(monkeypatch, tmp_path):
    import pytest
    api = client.Looma(api_url="https://example.test", key="test")
    job = client.Job(api, {"type": "method", "id": "method-1", "status": "succeeded",
                           "has_result": False})
    monkeypatch.setattr(api, "job", lambda id: job)
    with pytest.raises(client.LoomaError, match="нет сохранённого ответа"):
        mcp.Server(looma=api).looma_job(job.id, out=str(tmp_path / "absent"))
    assert not (tmp_path / "absent").exists()
    job.doc["status"] = "interrupted"
    with pytest.raises(client.LoomaError, match="interrupted"):
        job.wait()


def test_status_only_shows_active_method_contract(monkeypatch, capsys):
    from loomafloat import cli
    from types import SimpleNamespace
    def release(number):
        return {"number": number, "status": "ready", "manifest": {
            "file_values": {"settings": "internal_file"},
            "methods": {"solve": {"version": number, "target": {"mode": "job", "gpu": "internal_model"},
                                  "body": {"private": "internal_template"}, "input": {"points": "array"}}}}}
    doc = {"name": "route", "slug": "route-37", "id": "app-123",
           "staging_release": 5, "prod_release": 3, "releases": [release(i) for i in [6, 5, 3]],
           "environments": [{"environment": "prod", "state": "ok", "release": 3},
                            {"environment": "staging", "state": "ok", "release": 5}]}
    api = client.Looma(api_url="https://example.test", key="test")
    monkeypatch.setattr(api.apps, "get", lambda name: doc)
    monkeypatch.setattr(cli, "_looma", lambda args: api)
    cli.cmd_status(SimpleNamespace(app="route"))
    output = capsys.readouterr().out
    assert "POST /v1/methods/route-37/solve/5?environment=staging" in output
    assert "POST /v1/methods/route-37/solve/3 · фоновое задание" in output
    assert "internal_" not in output and "solve/6" not in output
    server = mcp.Server(looma=api)
    status = server.looma_status("route")
    assert status["methods"]["prod"][0]["input"] == {"points": "array"}
    assert "internal_" not in json.dumps(status)
    doc["prod_release"] = None
    assert server.looma_status("route")["methods"]["prod"] == []


def test_method_context_is_request_local(monkeypatch):
    import asyncio
    from loomafloat import MethodContext

    seen = []

    def request(method, url, *, key, body, headers, timeout):
        seen.append((json.loads(body)["n"], headers.get("X-Looma-Parent-Operation")))
        return 200, {}, b"{}"

    monkeypatch.setattr(client, "request", request)
    api = client.Looma(api_url="https://example.test", key="test")

    async def app(scope, receive, send):
        await asyncio.sleep(0)
        api.method("s", "op", 1, {"n": scope["n"]})
        if scope["n"] == 2:
            raise asyncio.CancelledError

    middleware = MethodContext(app)

    async def one(n):
        try:
            await middleware({"type": "http", "n": n,
                              "headers": [(b"x-looma-operation", f"op{n}".encode())]}, None, None)
        except asyncio.CancelledError:
            assert n == 2
        api.method("s", "op", 1, {"n": n + 2})

    async def main():
        await asyncio.gather(one(1), one(2))

    asyncio.run(main())
    assert sorted(seen) == [(1, "op1"), (2, "op2"), (3, None), (4, None)]


def test_manifest_release_url(monkeypatch):
    monkeypatch.setattr(client, "send_json", lambda method, url, body, **kw: (method, url, body))
    api = client.Looma(api_url="https://example.test", key="test")
    method, url, data = api.apps.release_methods("demo", "methods: {}")
    assert method == "POST" and url.endswith("/v1/apps/demo/method-releases")
    assert data == {"manifest": "methods: {}"}


def test_job_list_retains_client_scope(monkeypatch):
    def request(method, url, **kwargs):
        assert method == "GET"
        ref = kwargs["headers"]["X-Looma-Client"]
        job = {"id": "method-" + ref, "status": "succeeded", "type": "method"}
        if url.endswith("/v1/jobs?type=method&limit=1"):
            return 200, {}, json.dumps({"data": [job]}).encode()
        assert url.endswith("/v1/jobs/" + job["id"])
        return 200, {}, json.dumps(job).encode()

    monkeypatch.setattr(client, "request", request)
    root = client.Looma(api_url="https://example.test", key="project-key")
    for ref in ("alice", "bob"):
        scoped = root.for_client(ref)
        [item] = scoped.jobs("method", limit=1)
        assert item["id"] == scoped.job(item["id"]).id == "method-" + ref


def test_media_protocol_job_and_video_client(monkeypatch):
    import json
    from loomafloat import client as sdk
    model = "methods/test/draw@1"
    who = sdk.Looma(api_url="https://test.invalid", key="test", client="user")
    posted = []
    def post(verb, url, data, **kw):
        assert kw["headers"]["X-Looma-Client"] == "user"
        posted.append(data)
        return {"id": "method-123", "status": "queued", "type": "method", "data": []}
    def fetch(verb, url, **kw):
        assert kw["headers"]["X-Looma-Client"] == "user"
        expected = "/v1/videos/" if video_call else "/v1/jobs/"
        assert expected + "method-123" in url
        if url.endswith("/content"):
            return 200, {}, b"media"
        state = "succeeded" if expected == "/v1/jobs/" else "completed"
        return 200, {}, json.dumps({"id": "method-123", "status": state}).encode()
    monkeypatch.setattr(sdk, "request", fetch)
    monkeypatch.setattr(sdk, "send_json", post)
    monkeypatch.setattr(who, "models", lambda q: [{"id": q, "mode": "sync"}])
    video_call = False
    assert who.image(model, "pic") == []
    assert posted.pop() == {"model": model, "prompt": "pic"}
    monkeypatch.setattr(who, "models", lambda q: [{"id": q, "mode": "job"}])
    assert who.image(model, "pic") == [b"media"]
    assert posted.pop() == {"type": "image", "input": {"model": model, "prompt": "pic"}}
    video_call = True
    video = who.video(model, "movie").wait(timeout_s=0)
    assert posted.pop() == {"model": model, "prompt": "movie"}
    assert video.status == "completed" and video.content() == b"media"


def test_client_exports_resolve():
    from loomafloat import client
    assert all(hasattr(client, symbol) for symbol in client.__all__)
