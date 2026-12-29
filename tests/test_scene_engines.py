import importlib.util
import json
from pathlib import Path
from threading import Thread
from urllib.request import urlopen
from urllib.error import HTTPError
from http.server import ThreadingHTTPServer

import pytest
import yaml


@pytest.mark.parametrize("size", [8, 64])
def test_scene(size):
    folder = Path(__file__).parents[1] / "engines" / f"scene-{size}"
    manifest = yaml.safe_load((folder / "looma-engine.yaml").read_text())
    path = folder / manifest["package"] / "server.py"
    spec = importlib.util.spec_from_file_location("scene", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    op = manifest["execution"]["operations"]["studio/render@1"]
    with ThreadingHTTPServer(("127.0.0.1", 0), module.Handler) as httpd:
        worker = Thread(target=httpd.serve_forever, daemon=True)
        worker.start()
        url = f"http://127.0.0.1:{httpd.server_port}"
        try:
            with urlopen(url + "/health", timeout=3) as health:
                assert health.status == 200
                assert json.load(health)["status"] == "ok"
            for n in (8, 16, 65):
                data = json.dumps({"tracks": n, "scene": {"title": "Demo"}}).encode()
                if n <= size:
                    with urlopen(url + op["path"], data, timeout=3) as answer:
                        assert len(json.load(answer)["text"].splitlines()) == n
                else:
                    with pytest.raises(HTTPError) as err:
                        urlopen(url + op["path"], data, timeout=3)
                    assert err.value.code == 400
        finally:
            httpd.shutdown()
            worker.join()
