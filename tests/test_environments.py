"""Окружение движка (`environment`): разбор манифеста, `${ИМЯ}` в команде,
образ по Dockerfile (kit собирает его и подаёт по отпечатку), запуск у себя,
показ окружения и образцы `llama-cpp`, `perl-api`, `ring-image`."""

from __future__ import annotations

import builtins
import importlib.util
import io
import json
import os
import shutil
import sys
import tarfile
import urllib.request
from pathlib import Path

import pytest

import fake_api
from loomafloat import cli, images, ops, ranks
from loomafloat.pack import engine_files

TESTS = Path(__file__).resolve().parent
ENGINES = TESTS.parent / "engines"
REF = "ghcr.io/anna/solver@sha256:" + "a" * 64
REGISTRY_DIGEST = "sha256:" + "d" * 64


@pytest.fixture(params=["yaml", "plain"])
def parse(request, monkeypatch):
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
    return ranks.parse_manifest


@pytest.fixture
def docker(tmp_path, monkeypatch):
    """Подставной `docker` в PATH (`fake_docker.py`); ответ: файл, куда он
    пишет свои вызовы."""
    folder = tmp_path / "bin"
    folder.mkdir()
    script = folder / "docker"
    script.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{TESTS / "fake_docker.py"}" "$@"\n')
    script.chmod(0o755)
    log = tmp_path / "docker.log"
    monkeypatch.setenv("PATH", f"{folder}:{os.environ.get('PATH', '')}")
    monkeypatch.setenv("FAKE_DOCKER_LOG", str(log))
    monkeypatch.delenv("FAKE_DOCKER_FAIL", raising=False)
    monkeypatch.delenv(images.REPO_ENV, raising=False)
    return log


def _built(folder: Path, repo: str) -> str:
    """Какой ref kit впишет образу папки: репозиторий, тег по файлам подачи и
    отпечаток подставного реестра."""
    files = images.context_files(folder, engine_files(folder), "Dockerfile")
    return f"{repo}:{images.source_tag(folder, files)}@{REGISTRY_DIGEST}"


def _calls(log: Path) -> list:
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def _engine(tmp_path: Path, environment: str, *, name="solver", dockerfile=True,
            command="command: [/app/serve, --port, \"${LOOMA_SERVE_PORT}\"]\n") -> Path:
    folder = tmp_path / name
    folder.mkdir()
    (folder / "looma-engine.yaml").write_text(
        f"name: {name}\nkinds: [api]\n{environment}{command}weights: none\n")
    if dockerfile:
        (folder / "Dockerfile").write_text("FROM python:3.12-slim\nCOPY . /app\n")
    (folder / "serve.py").write_text("print('ok')\n")
    return folder


# ------------------------------------------------------------ манифест
@pytest.mark.parametrize("block, expected", [
    ('environment: {image: {ref: "%s", dockerfile: Dockerfile, port: 9000}}\n' % REF,
     {"kind": "image", "declared": True, "ref": REF, "dockerfile": "Dockerfile", "port": 9000}),
    ("environment:\n  image:\n    ref: python:3.12@sha256:%s   # база\n"
     "    dockerfile: Dockerfile\n" % ("b" * 64),
     {"kind": "image", "declared": True, "ref": "python:3.12@sha256:" + "b" * 64,
      "dockerfile": "Dockerfile", "port": 8000}),
    ("environment:\n  # без окружения\n  none: {}\n", {"kind": "none", "declared": True}),
    ("environment:\n  python:\n    requirements: requirements.txt\n",
     {"kind": "python", "declared": True}),
    ("environment: {none: {}}\n", {"kind": "none", "declared": True}),
    ("", {"kind": "python", "declared": False}),
])
def test_окружение_из_манифеста(parse, block, expected):
    found = parse("name: x\n" + block + "command: [perl, s.pl]\n")["environment"]
    assert found == expected


@pytest.mark.parametrize("block", [
    "environment: {python: {}, none: {}}\n",
    "environment:\n  python: {}\n  none: {}\n",
    "environment:\n  docker: {}\n",
    "environment: {}\n",
])
def test_окружение_ровно_одного_вида(parse, block):
    found = parse("name: x\n" + block)["environment"]
    assert found["kind"] == "" and "ровно один вид" in found["error"]


def test_подстановка_переменных_как_на_узле():
    env = {"LOOMA_SERVE_PORT": "8123", "LOOMA_MODEL": "Qwen/Qwen3-0.6B-GGUF"}
    assert ranks.expand(["/app/s", "--port", "${LOOMA_SERVE_PORT}", "-hf", "${LOOMA_MODEL}",
                         "$HOME", "a${LOOMA_SERVE_PORT}b"], env) == \
        ["/app/s", "--port", "8123", "-hf", "Qwen/Qwen3-0.6B-GGUF", "$HOME", "a8123b"]
    with pytest.raises(ranks.RanksError, match=r"\$\{LOOMA_NOPE\}, а таких переменных"):
        ranks.expand(["x", "${LOOMA_NOPE}", "${LOOMA_NOPE}"], env)
    with pytest.raises(ranks.RanksError, match="LOOMA_MODEL задаёт --weights"):
        ranks.expand(["x", "${LOOMA_MODEL}"], {})


# ------------------------------------------------------------ у себя
@pytest.mark.skipif(shutil.which("perl") is None, reason="нет perl")
def test_движок_без_окружения_на_perl_у_себя():
    """Образец `perl-api`: команда не на Python, порт подставлен в неё."""
    seen = {}

    def call(group):
        request = urllib.request.Request(f"http://127.0.0.1:{group.ports[0]}/wc",
                                         data="раз два\nтри\n".encode(), method="POST")
        with urllib.request.urlopen(request, timeout=10) as answer:
            seen.update(json.loads(answer.read()))
        return True

    lines = []
    code = ranks.run(ENGINES / "perl-api", ranks=None, port=ranks.free_port(),
                     say=lines.append, ready_timeout=20, until=call)
    assert code == 0
    assert seen == {"model": "perl-api", "lines": 2, "words": 3, "chars": 12, "bytes": 21}
    assert any("слушаю 127.0.0.1" in line for line in lines)
    assert any("по адресам самой службы" in line for line in lines), "не чат: без curl чата"


def test_нет_переменной_в_команде_отказ(tmp_path):
    folder = _engine(tmp_path, "environment: {none: {}}\n", dockerfile=False,
                     command='command: [sh, -c, "sleep 5", "${LOOMA_NOPE}"]\n')
    with pytest.raises(ranks.RanksError, match=r"\$\{LOOMA_NOPE\}"):
        ranks.run(folder, ranks=None, port=ranks.free_port(), say=lambda _l: None,
                  ready_timeout=5)


def test_образ_у_себя_нужна_сеть_хоста(tmp_path, monkeypatch):
    assert "macOS" in images.host_network_refusal("darwin")
    assert "Windows" in images.host_network_refusal("win32")
    folder = _engine(tmp_path, 'environment: {image: {ref: "%s"}}\n' % REF, dockerfile=False)
    monkeypatch.setattr(images, "host_network_refusal", lambda: "нет сети хоста")
    with pytest.raises(ranks.RanksError, match="нет сети хоста"):
        ranks.run(folder, ranks=None, port=ranks.free_port(), say=lambda _l: None)


def test_образ_у_себя_два_ранга_через_docker(docker, monkeypatch, tmp_path):
    """`ring-image` у себя: каждый ранг идёт `docker run` с сетью хоста, ENV
    образа под переменными договора, канал на петле; ответ обходит ранги."""
    monkeypatch.setattr(images, "host_network_refusal", lambda: "")
    monkeypatch.setenv("FAKE_DOCKER_ROOT", str(ENGINES / "ring-image"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    seen = {}

    def call(group):
        request = urllib.request.Request(
            f"http://127.0.0.1:{group.ports[0]}/v1/chat/completions", method="POST",
            data=json.dumps({"messages": [{"role": "user", "content": "привет"}]}).encode(),
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=40) as answer:
            seen.update(json.loads(answer.read()))
        return True

    lines = []
    code = ranks.run(ENGINES / "ring-image", ranks=None, port=ranks.free_port(),
                     say=lines.append, ready_timeout=30, until=call)
    assert code == 0, lines
    assert seen["choices"][0]["message"]["content"] == "привет (круг: 0 → 1 → 0)"
    calls = _calls(docker)
    build = [c for c in calls if c[0] == "build"][0]
    assert build[1].startswith("--file=") and build[1].endswith("/context/Dockerfile"), \
        "нет ref: образ собирается здесь, из копии с файлами подачи"
    assert build[2].startswith("--tag=looma-local/ring-image:src-")
    runs = [c for c in calls if c[0] == "run"]
    assert len(runs) == 2
    first = next(r for r in runs if any(v.startswith("--name=") and v.endswith("-r0")
                                        for v in r))
    assert "--network=host" in first and "--read-only" in first
    assert "--workdir=/app" in first, "WORKDIR образа"
    assert any(v.endswith(":/cache") for v in first) and any(v.endswith(":/work") for v in first)
    assert not any(v.startswith("--gpus") for v in first), "Docker карт не видит: без карты"
    assert any("ранги запускаются без карты" in line for line in lines)
    env = dict(v.split("=", 2)[1:] for v in first if v.startswith("--env="))
    assert env["LOOMA_RANK"] == "0", "договор поверх ENV образа"
    assert env["FROM_IMAGE"] == "1" and env["TMPDIR"] == "/tmp" and env["HOME"] == "/work"
    assert env["HF_HUB_CACHE"] == "/cache/huggingface/hub"
    assert env["LOOMA_AGENT_URL"].startswith("http://127.0.0.1:")
    assert "--entrypoint=python" in first
    assert sum(1 for c in calls if c[0] == "stop") == 2, "контейнеры рангов сняты"


def test_переменные_в_entrypoint_образа_без_command_отказ(tmp_path):
    """Площадка отклоняет образ без command, у которого `${ИМЯ}` в ENTRYPOINT
    или CMD; у себя так же. Без переменных команда образа идёт как есть."""
    config = {"entrypoint": ["/s"], "cmd": ["--port", "${LOOMA_SERVE_PORT}"], "workdir": "",
              "env": {}}
    group = ranks.Ranks(tmp_path, count=1, command=[], port=18000,
                        image={"image": REF, "config": config, "cache": tmp_path,
                               "visible": [], "gpus": False})
    with pytest.raises(ranks.RanksError, match="Назовите command"):
        group.argv_of(0)
    config["cmd"] = ["--port", "8000", "$HOME"]
    argv, _env, _cwd = group.argv_of(0)
    assert argv[argv.index("--entrypoint=/s"):] == ["--entrypoint=/s", REF, "--port", "8000",
                                                    "$HOME"]
    assert "--workdir=/work" in argv, "WORKDIR не задан: /work"
    group.stop()


def test_подстановка_у_себя_только_из_переменных_задачи(tmp_path, monkeypatch):
    """Узел подставляет `${ИМЯ}` только из окружения задачи (PATH, HOME,
    TMPDIR, LOOMA_*): переменная автора у себя тоже не подставляется."""
    monkeypatch.setenv("MY_OWN_TOKEN", "x")
    group = ranks.Ranks(tmp_path, count=1, command=["echo", "${MY_OWN_TOKEN}"], port=18000)
    with pytest.raises(ranks.RanksError, match=r"\$\{MY_OWN_TOKEN\}"):
        group.argv_of(0)
    group = ranks.Ranks(tmp_path, count=1, port=18000,
                        command=["echo", "${LOOMA_SERVE_PORT}", "${HOME}", "${PATH}"])
    argv, env, _cwd = group.argv_of(0)
    assert argv[1] == "18000" and argv[2] == os.environ["HOME"]
    assert env["MY_OWN_TOKEN"] == "x", "сам процесс окружение автора видит"
    group.channel.stop()


@pytest.mark.parametrize("block, expected", [
    ("", ["cuda"]),
    ("requires:\n  device: [cuda, cpu]\n  ram_gib: 1\n", ["cuda", "cpu"]),
    ("requires: {device: [cpu], ram_gib: 1}\n", ["cpu"]),
    ("requires:\n  ram_gib: 1\n  device:\n    - mps\n    - cpu\n", ["mps", "cpu"]),
    ("requires:\n  device: cpu\n", ["cpu"]),
])
def test_устройства_движка(parse, block, expected):
    assert parse(f"name: x\ncommand: [x]\n{block}")["device"] == expected


def test_карта_образу_только_когда_нужна_и_есть(docker, monkeypatch):
    lines = []
    monkeypatch.delenv("FAKE_DOCKER_GPU", raising=False)
    assert ranks._image_gpus(["cpu"], lines.append) is False
    assert _calls(docker) == [], "движку без cuda Docker не спрашивается"
    assert ranks._image_gpus(["cuda", "cpu"], lines.append) is False
    assert "без карты" in lines[-1]
    with pytest.raises(ranks.RanksError, match="NVIDIA Container Toolkit"):
        ranks._image_gpus(["cuda"], lines.append)
    for kind in ("runtime", "cdi"):
        monkeypatch.setenv("FAKE_DOCKER_GPU", kind)
        assert ranks._image_gpus(["cuda"], lines.append) is True


# ------------------------------------------------------------ образ: сборка
def test_архитектуры_и_реестр():
    assert images.arches(None) == ["amd64"]
    assert images.arches(["linux/arm64,amd64", "arm64"]) == ["arm64", "amd64"]
    with pytest.raises(images.ImageError, match="amd64 или arm64"):
        images.arches(["riscv64"])
    assert images.repo_of("https://ghcr.io/anna/solver/", own=False) == "ghcr.io/anna/solver"
    assert images.repo_of("", own=True, env={images.REPO_ENV: "anna/solver"}) == "anna/solver"
    assert images.repo_of("", own=False, env={images.REPO_ENV: "anna/solver"}) == "", \
        "на ревью реестр только флагом"
    with pytest.raises(images.ImageError, match="без тега"):
        images.repo_of("ghcr.io/anna/solver:1", own=True)
    with pytest.raises(images.ImageError, match="строчными"):
        images.repo_of("Anna", own=True)
    assert images.registry_of("ghcr.io/anna/solver") == "ghcr.io"
    assert images.registry_of("localhost:5000/anna/solver") == "localhost:5000"
    assert images.registry_of("anna/solver") == "docker.io"
    assert images.emulated(["amd64", "arm64"], "arm64") == ["amd64"]
    assert images.emulated(["amd64"], "x86_64") == []


def test_тег_по_содержимому_папки(tmp_path):
    (tmp_path / "a.py").write_text("1")
    first = images.source_tag(tmp_path, ["a.py"])
    assert first == images.source_tag(tmp_path, ["a.py"]) and first.startswith("src-")
    (tmp_path / "a.py").write_text("2")
    assert images.source_tag(tmp_path, ["a.py"]) != first


@pytest.mark.parametrize("text, expected", [
    ("name: x\nenvironment: {image: {dockerfile: Dockerfile}}\n",
     'name: x\nenvironment: {image: {ref: "R", dockerfile: Dockerfile}}\n'),
    ('name: x\nenvironment: {image: {ref: "old", dockerfile: D}}\n',
     'name: x\nenvironment: {image: {ref: "R", dockerfile: D}}\n'),
    ("environment:\n  image: {dockerfile: Dockerfile}   # сборка\ncommand: [x]\n",
     'environment:\n  image: {ref: "R", dockerfile: Dockerfile}   # сборка\ncommand: [x]\n'),
    ("environment:\n  image:\n    dockerfile: Dockerfile\ncommand: [x]\n",
     'environment:\n  image:\n    ref: "R"\n    dockerfile: Dockerfile\ncommand: [x]\n'),
    ("environment:\n  image:\n    # образ\n    ref: old   # прежний\n    dockerfile: D\n",
     'environment:\n  image:\n    # образ\n    ref: "R"   # прежний\n    dockerfile: D\n'),
])
def test_ref_вписывается_в_манифест(text, expected):
    assert images.with_ref(text, "R") == expected


def test_ref_некуда_вписать():
    with pytest.raises(images.ImageError, match="нет блока environment"):
        images.with_ref("name: x\n", "R")
    with pytest.raises(images.ImageError, match="нет image"):
        images.with_ref("environment:\n  none: {}\n", "R")


def test_запуск_ранга_образа_командой_docker(tmp_path):
    argv = images.run_argv(REF, name="looma-g-r0", command=["/app/s", "--port", "8001"],
                           env={"LOOMA_RANK": "0"}, workdir="/work", work=tmp_path / "w",
                           cache=tmp_path / "c", cards=["2", "3"], gpus=True)
    assert argv[:5] == ["docker", "run", "--rm", "--name=looma-g-r0", "--network=host"]
    assert '--gpus="device=2,3"' in argv and "--gpus=all" not in argv
    assert argv[argv.index("--entrypoint=/app/s"):] == ["--entrypoint=/app/s", REF, "--port",
                                                        "8001"]
    plain = images.run_argv(REF, name="n", command=[], env={}, workdir="/app",
                            work=tmp_path, cache=tmp_path, cards=["0"], gpus=False)
    assert plain[-1] == REF and not any(v.startswith("--gpus") for v in plain), \
        "карты только с gpus"
    assert not any(v.startswith("--entrypoint") for v in plain)


@pytest.mark.parametrize("bad", ["--privileged", "ghcr.io/anna/solver:1",
                                 "Anna/x@sha256:" + "a" * 64, "x@sha256:abc"])
def test_ref_только_по_шаблону(tmp_path, bad):
    with pytest.raises(images.ImageError, match="отпечатк"):
        images.check_ref(bad)
    with pytest.raises(images.ImageError):
        images.pull(bad, say=lambda _l: None)
    with pytest.raises(images.ImageError):
        images.run_argv(bad, name="n", command=[], env={}, workdir="/app", work=tmp_path,
                        cache=tmp_path, cards=None, gpus=False)
    # Значения из манифеста и образа идут через `=` и флагами docker не становятся.
    argv = images.run_argv(REF, name="n", command=["--privileged", "x"], env={},
                           workdir="--privileged", work=tmp_path, cache=tmp_path, cards=None,
                           gpus=False)
    assert "--privileged" not in argv
    assert images.check_ref("localhost:5000/a/b:src-0123456789ab@sha256:" + "d" * 64)


def test_образ_у_себя_ref_проверяется_до_pull(tmp_path, docker, monkeypatch):
    folder = _engine(tmp_path, 'environment: {image: {ref: "--privileged"}}\n',
                     dockerfile=False)
    monkeypatch.setattr(images, "host_network_refusal", lambda: "")
    with pytest.raises(ranks.RanksError, match="по отпечатку"):
        ranks.run(folder, ranks=None, port=ranks.free_port(), say=lambda _l: None)
    assert _calls(docker) == [], "docker не вызывался"


def test_свой_код_образ_по_dockerfile_собирается_и_подаётся_по_отпечатку(
        tmp_path, docker, monkeypatch):
    folder = _engine(tmp_path, "environment:\n  image:\n    dockerfile: Dockerfile\n")
    before = (folder / "looma-engine.yaml").read_text()
    with pytest.raises(ops.OpError, match="--image-repo ghcr.io/<вы>/solver"):
        ops.engine_archive(folder, own=True, say=lambda _l: None)
    assert _calls(docker) == [], "без реестра сборки нет"
    monkeypatch.setenv(images.REPO_ENV, "ghcr.io/anna/solver")
    lines = []
    found = ops.engine_archive(folder, own=True, arch=["amd64"], say=lines.append)
    built = _built(folder, "ghcr.io/anna/solver")
    assert found["image"] == built, "отпечаток берётся у реестра, тег по файлам подачи"
    with tarfile.open(fileobj=io.BytesIO(found["data"])) as tar:
        sent = tar.extractfile("engine/looma-engine.yaml").read().decode()
    assert ranks.parse_manifest(sent)["environment"]["ref"] == built
    assert (folder / "looma-engine.yaml").read_text() == before, "папка автора не меняется"
    build = next(c for c in _calls(docker) if c[:2] == ["buildx", "build"])
    assert build[build.index("--platform") + 1] == "linux/amd64" and "--push" in build
    assert build[build.index("--tag") + 1].startswith("ghcr.io/anna/solver:src-")
    assert any("Package settings" in w for w in found["warnings"]), "ghcr закрывает пакет"
    assert any("Package settings" in line for line in lines), "сказано до подачи"
    assert any(f'ref: "{built}"' in note for note in found["notes"])
    assert any(line.startswith("#5 [2/3]") for line in lines), "строки сборки видны"


def test_в_контекст_сборки_только_файлы_подачи(tmp_path, docker, monkeypatch):
    """`COPY . .` не положит в открытый образ `.env`, историю `.git` и то, что
    автор убрал в `.loomaignore`: контекст собирается из файлов подачи."""
    folder = _engine(tmp_path, "environment:\n  image:\n    dockerfile: Dockerfile\n")
    (folder / ".env").write_text("TOKEN=secret\n")
    (folder / ".env.local").write_text("TOKEN=secret\n")
    (folder / ".git").mkdir()
    (folder / ".git" / "config").write_text("[remote]\n")
    (folder / "data").mkdir()
    (folder / "data" / "big.bin").write_text("x")
    (folder / ".loomaignore").write_text("data/\n")
    (folder / ".dockerignore").write_text("*.md\n")
    listing = tmp_path / "context.json"
    monkeypatch.setenv("FAKE_DOCKER_CONTEXT", str(listing))
    ops.engine_archive(folder, own=True, image_repo="ghcr.io/anna/solver", say=lambda _l: None)
    sent = json.loads(listing.read_text())
    assert sent == [".dockerignore", ".loomaignore", "Dockerfile", "looma-engine.yaml",
                    "serve.py"]
    build = next(c for c in _calls(docker) if c[:2] == ["buildx", "build"])
    assert str(folder) not in build[-1], "контекст не сама папка автора"
    listing.unlink()
    files = images.context_files(folder, engine_files(folder), "Dockerfile")
    images.build_local(folder, "Dockerfile", "looma-local/solver:src-0123456789ab",
                       files=files, say=lambda _l: None)
    assert json.loads(listing.read_text()) == sent, "у себя тот же контекст"


def test_на_ревью_образ_собирается_только_по_флагу(tmp_path, docker, monkeypatch):
    folder = _engine(tmp_path, "environment:\n  image:\n    dockerfile: Dockerfile\n")
    monkeypatch.setenv(images.REPO_ENV, "ghcr.io/anna/solver")
    found = ops.engine_archive(folder, own=False, say=lambda _l: None)
    assert found["image"] == "" and _calls(docker) == []
    assert "в песочнице" in found["notes"][0] and "--image-repo" in found["notes"][0]
    lines = []
    found = ops.engine_archive(folder, own=False, image_repo="anna/solver",
                               arch=["amd64,arm64"], say=lines.append)
    assert found["image"] == _built(folder, "anna/solver")
    assert any("ревью читает каждую сборку образа (amd64, arm64)" in line for line in lines)
    assert not any("Package settings" in n for n in found["notes"]), "Docker Hub не ghcr"


def test_ref_сверяется_с_папкой(tmp_path, docker, monkeypatch):
    """Автор вписал ref и правит папку: с реестром kit собирает новый образ, без
    реестра предупреждает, что уйдёт прежний. Та же папка: сборки нет."""
    folder = _engine(tmp_path, "environment:\n  image:\n    dockerfile: Dockerfile\n")
    current = _built(folder, "ghcr.io/anna/solver")
    manifest = folder / "looma-engine.yaml"
    manifest.write_text(images.with_ref(manifest.read_text(), current))
    assert _built(folder, "ghcr.io/anna/solver") == current, "ref в манифесте тег не меняет"
    monkeypatch.setenv(images.REPO_ENV, "ghcr.io/anna/solver")
    lines = []
    found = ops.engine_archive(folder, own=True, say=lines.append)
    assert found["image"] == "" and _calls(docker) == [] and not found["warnings"]
    assert "сборка не нужна" in lines[-1]
    (folder / "serve.py").write_text("print('новое')\n")
    found = ops.engine_archive(folder, own=True, say=lambda _l: None)
    assert found["image"] == _built(folder, "ghcr.io/anna/solver") != current, \
        "папка изменилась, реестр известен: новый образ"
    monkeypatch.delenv(images.REPO_ENV)
    found = ops.engine_archive(folder, own=False, say=lambda _l: None)
    assert found["image"] == ""
    assert "правки в него не попали" in found["warnings"][0]
    assert "--image-repo ghcr.io/anna/solver" in found["warnings"][0]
    assert "ревью увидит Dockerfile" in found["warnings"][0]


def test_готовый_образ_без_тега_папки(tmp_path, docker, monkeypatch):
    folder = _engine(tmp_path, 'environment: {image: {ref: "%s", dockerfile: Dockerfile}}\n'
                     % REF)
    found = ops.engine_archive(folder, own=True, say=lambda _l: None)
    assert found["image"] == "" and _calls(docker) == []
    assert "как есть" in found["warnings"][0], "без реестра: предупреждение словами"
    found = ops.engine_archive(folder, own=True, image_repo="ghcr.io/anna/solver",
                               say=lambda _l: None)
    assert found["image"].endswith(REGISTRY_DIGEST), "с реестром собирается заново"
    (folder / "Dockerfile").write_text(f"# только база\nFROM {REF}\n")
    monkeypatch.setenv(images.REPO_ENV, "ghcr.io/anna/solver")
    before = len(_calls(docker))
    found = ops.engine_archive(folder, own=True, say=lambda _l: None)
    assert found["image"] == "" and not found["warnings"] and len(_calls(docker)) == before, \
        "Dockerfile из одной строки FROM того же образа: собирать нечего"


def test_отказы_сборки_словами(tmp_path, docker, monkeypatch):
    image = _engine(tmp_path, "environment:\n  image:\n    dockerfile: Dockerfile\n")
    none = _engine(tmp_path, "environment: {none: {}}\n", name="plain", dockerfile=False)
    legacy = _engine(tmp_path, "image:\n  dockerfile: Dockerfile\n", name="box")
    with pytest.raises(ops.OpError, match="не image"):
        ops.engine_archive(none, own=True, image_repo="anna/x", say=lambda _l: None)
    with pytest.raises(ops.OpError, match="старый блок image"):
        ops.engine_archive(legacy, own=True, say=lambda _l: None)
    ref_only = _engine(tmp_path, 'environment: {image: {ref: "%s"}}\n' % REF, name="ready",
                       dockerfile=False)
    with pytest.raises(ops.OpError, match="нет dockerfile"):
        ops.engine_archive(ref_only, own=True, image_repo="anna/x", say=lambda _l: None)
    monkeypatch.setenv("FAKE_DOCKER_FAIL", "auth")
    with pytest.raises(ops.OpError, match="docker login ghcr.io"):
        ops.engine_archive(image, own=True, image_repo="ghcr.io/anna/x", say=lambda _l: None)
    monkeypatch.setenv("FAKE_DOCKER_FAIL", "build")
    with pytest.raises(ops.OpError) as plain:
        ops.engine_archive(image, own=True, image_repo="ghcr.io/anna/x", say=lambda _l: None)
    assert "последние строки" not in str(plain.value), "у CLI строки уже на экране"
    with pytest.raises(ops.OpError) as tailed:
        ops.engine_archive(image, own=True, image_repo="ghcr.io/anna/x", say=lambda _l: None,
                           build_tail=True)
    assert "последние строки сборки:" in str(tailed.value)
    assert "did not complete: exit code: 2" in str(tailed.value)
    assert "Bearer ***" in str(tailed.value) and "abcdefghijklmnop" not in str(tailed.value)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    with pytest.raises(ops.OpError, match="нет docker"):
        ops.engine_archive(image, own=True, image_repo="ghcr.io/anna/x", say=lambda _l: None)


def test_у_расширения_образа_нет(tmp_path):
    folder = tmp_path / "upper"
    folder.mkdir()
    (folder / "looma-extension.yaml").write_text("name: upper\nextends: anna/echo\n")
    with pytest.raises(ops.OpError, match="у расширения"):
        ops.engine_archive(folder, own=True, image_repo="anna/x", say=lambda _l: None)


# ------------------------------------------------------------ показ
def test_окружение_строкой():
    assert ops.environment_text({"kind": "image", "ref": REF, "architectures": ["amd64"],
                                 "size": 3 * 2**30, "base": {"ref": "python:3.12"}}) == \
        f"образ {REF}, под amd64, 3.0 ГиБ, база python:3.12"
    assert "песочнице" in ops.environment_text({"kind": "image", "dockerfile": "Dockerfile"})
    assert ops.environment_text({"kind": "none"}) == "без окружения: команда в папке движка"
    assert ops.environment_text({"kind": "python", "requirements": ["a", "b"]}) == \
        "Python узла и пакеты pip (2)"
    assert ops.environment_text(None) == ""
    lines = ops.code_lines({"ref": "bob/llm", "number": 1, "kind": "engine",
                            "source": {"upload": "ab"}, "environment": {"kind": "image",
                                                                        "ref": REF},
                            "command": ["/app/s"], "requirements": [], "files": []})
    assert f"  окружение: образ {REF}" in lines and "  файлы: нет, код движка в образе" in lines
    lines = ops.code_lines({"ref": "bob/llm", "number": 1, "kind": "engine",
                            "source": {"upload": "ab"}, "environment": {"kind": "image",
                                                                        "ref": REF},
                            "command": [], "files": [{"name": "Dockerfile", "size": 9}]})
    assert any("на узел они не едут" in line for line in lines)


def _login(base, capsys):
    assert cli.main(["--api", base, "login", "--key", fake_api.KEY]) == 0
    capsys.readouterr()


@pytest.fixture
def api(tmp_path, monkeypatch):
    server, state = fake_api.start()
    monkeypatch.setenv("LOOMA_CONFIG", str(tmp_path / "config.json"))
    for name in ("LOOMA_API_KEY", "LOOMA_APP_TOKEN", "LOOMA_API_URL"):
        monkeypatch.delenv(name, raising=False)
    yield f"http://127.0.0.1:{server.server_port}", state
    server.shutdown()


def test_cli_try_образа_и_показ_окружения(api, capsys, docker):
    base, state = api
    _login(base, capsys)
    state.handle = "anna"
    code = cli.main(["engine", "try", str(ENGINES / "ring-image")])
    err = capsys.readouterr().err
    assert code == 1 and "--image-repo ghcr.io/<вы>/ring-image" in err
    code = cli.main(["engine", "try", str(ENGINES / "ring-image"), "--image-repo",
                     "ghcr.io/anna/ring-image"])
    out, err = capsys.readouterr()
    assert code == 0, err
    built = _built(ENGINES / "ring-image", "ghcr.io/anna/ring-image")
    assert f"образ {built} в реестре" in out
    assert out.index("Change visibility → Public") < out.index("    окружение:"), \
        "про закрытый пакет до подачи"
    assert f"    окружение: образ {built}" in out
    assert "Change visibility → Public" in out
    assert f'ref: "{built}"' in state.engine_manifests[-1]
    code = cli.main(["model", "check", "--engine", "anna/echo", "--own"])
    out, err = capsys.readouterr()
    assert code == 0, err
    assert f"движок anna/echo: окружение образ {built}" in out
    code = cli.main(["build", "list"])
    out = capsys.readouterr().out
    assert f"окружение: образ {built}" in out


def test_cli_submit_по_флагу_и_без(api, capsys, docker):
    base, state = api
    _login(base, capsys)
    state.handle = "anna"
    code = cli.main(["engine", "submit", str(ENGINES / "llama-cpp")])
    out, err = capsys.readouterr()
    assert code == 0, err
    assert _calls(docker) == [], "готовый ref: без сборки"
    assert "    окружение: образ ghcr.io/ggml-org/llama.cpp:server-cuda-" in out
    code = cli.main(["engine", "submit", "--repo", "https://github.com/anna/x", "--commit",
                     "c" * 40, "--image-repo", "anna/x"])
    assert code == 1 and "из GitHub образ берётся по готовому ref" in capsys.readouterr().err


def test_mcp_try_с_реестром(api, tmp_path, docker, monkeypatch):
    from test_mcp import Session

    base, state = api
    state.handle = "anna"
    session = Session(base, tmp_path)
    try:
        error, made = session.tool("looma_engine_try", directory=str(ENGINES / "ring-image"),
                                   image_repo="ghcr.io/anna/ring-image")
        assert not error, made
        built = _built(ENGINES / "ring-image", "ghcr.io/anna/ring-image")
        assert made["image"] == built and made["environment_text"] == f"образ {built}"
        assert any("Public" in note for note in made["warnings"])
        error, found = session.tool("looma_model_check", engine="anna/echo", own_nodes=True)
        assert not error and found["environment"]["ref"] == built
        error, text = session.tool("looma_engine_try", directory=str(ENGINES / "perl-api"),
                                   image_repo="ghcr.io/anna/x")
        assert error and "не image" in text
    finally:
        session.close()


# ------------------------------------------------------------ образцы
def test_образцы_окружений():
    llama = ranks.read_manifest(ENGINES / "llama-cpp")
    ref = llama["environment"]["ref"]
    assert images.DIGEST.search(ref) and llama["environment"]["dockerfile"] == "Dockerfile"
    assert (ENGINES / "llama-cpp" / "Dockerfile").read_text().strip().endswith(f"FROM {ref}"), \
        "Dockerfile называет тот же образ, что ref: kit его не пересобирает"
    assert "${LOOMA_SERVE_PORT}" in llama["command"] and "${LOOMA_MODEL}" in llama["command"]
    assert llama["command"][llama["command"].index("--host") + 1] == "127.0.0.1"
    perl = ranks.read_manifest(ENGINES / "perl-api")
    assert perl["environment"]["kind"] == "none" and perl["command"][0] == "perl"
    ring = ranks.read_manifest(ENGINES / "ring-image")
    assert ring["environment"] == {"kind": "image", "declared": True, "ref": "",
                                   "dockerfile": "Dockerfile", "port": 8000}
    assert ring["ranks"] == (2, 2)


def test_кольцо_в_образе_та_же_служба():
    """Служба кольца одна: разойдись копии, образ проверял бы не то, что ring."""
    for name in ("server.py", "__init__.py"):
        assert (ENGINES / "ring" / "ring_engine" / name).read_bytes() == \
            (ENGINES / "ring-image" / "ring_engine" / name).read_bytes()
