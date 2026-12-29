from loomafloat import Looma
from loomafloat import client


def test_edits_use_scoped_key_and_version(monkeypatch):
    calls = []

    def sent(method, url, payload, *, key, headers, **options):
        calls.append((method, url, payload, key, headers))
        return {"id": "test"}

    monkeypatch.setattr(client, "send_json", sent)
    sdk = Looma(api_url="https://api.example.test/v1", key="service").for_person("editor")
    sdk.apps.new_document("studio", retry_key="new")
    sdk.apps.save_document("test", 2, {"format": "studio/scene@1"}, retry_key="save")
    sdk.apps.prepare_method("test", 3, "name: studio", retry_key="compile")
    sdk.apps.try_method("test", 3, 5, "draw", {}, retry_key="preview")
    sdk.apps.submit_method("test", 3, 5, retry_key="publish")
    assert [r[4]["Idempotency-Key"] for r in calls] == ["new", "save", "compile", "preview", "publish"]
    assert calls[1][0:2] == ("PUT", "https://api.example.test/v1/apps/test/document")
    assert calls[1][2]["revision"] == 2
    assert all(r[3] is sdk.key for r in calls)
    assert calls[-1][2] == {"revision": 3, "release": 5}
