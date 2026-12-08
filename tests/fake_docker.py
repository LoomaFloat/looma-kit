"""Подставной `docker` для проверок kit: сборка, отправка и запуск образа без
Docker и без сети.

Каждый вызов дописывается строкой JSON в `FAKE_DOCKER_LOG`. `docker run`
запускает команду образа прямо здесь, в папке `FAKE_DOCKER_ROOT` (содержимое
«образа»), с переменными из `--env`: как контейнер с сетью хоста.
`FAKE_DOCKER_FAIL=auth` роняет сборку отказом реестра, `build` ошибкой шага
со строкой, похожей на секрет. `FAKE_DOCKER_CONTEXT`: файл, куда сборка пишет
список файлов своего контекста. `FAKE_DOCKER_GPU`: `runtime` или `cdi`, так
`docker info` называет карты; иначе их нет.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

#: Отпечаток в реестре и отпечаток из отчёта сборки: kit берёт первый.
REGISTRY_DIGEST = "sha256:" + "d" * 64
METADATA_DIGEST = "sha256:" + "c" * 64
#: Настройки «образа»: ENV образа kit кладёт под переменные договора.
CONFIG = {"Entrypoint": None, "Cmd": ["python", "-m", "ring_engine.server"],
          "WorkingDir": "/app", "Env": ["PATH=/usr/local/bin:/usr/bin:/bin", "LOOMA_RANK=9",
                                        "FROM_IMAGE=1"]}
#: Флаги `docker run` со значением.
VALUED = {"--name", "--network", "--tmpfs", "--volume", "--workdir", "--user", "--gpus",
          "--env", "--entrypoint"}


def main(argv: list) -> int:
    log = os.environ.get("FAKE_DOCKER_LOG")
    if log:
        with open(log, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(argv, ensure_ascii=False) + "\n")
    if argv[:2] == ["buildx", "version"]:
        print("github.com/docker/buildx v0.25.0 fake")
        return 0
    if argv[:2] == ["buildx", "build"]:
        print("#1 [internal] load build definition from Dockerfile")
        context(argv[-1])
        if os.environ.get("FAKE_DOCKER_FAIL") == "auth":
            print("ERROR: failed to push: unauthorized: authentication required")
            return 1
        if os.environ.get("FAKE_DOCKER_FAIL") == "build":
            print("#6 [3/3] RUN curl -H 'Authorization: Bearer abcdefghijklmnop' x")
            print("#6 ERROR: process \"/bin/sh -c make\" did not complete: exit code: 2")
            return 1
        print("#5 [2/3] COPY ring_engine ./ring_engine")
        metadata = argv[argv.index("--metadata-file") + 1]
        with open(metadata, "w", encoding="utf-8") as handle:
            json.dump({"containerimage.digest": METADATA_DIGEST}, handle)
        return 0
    if argv[:3] == ["buildx", "imagetools", "inspect"]:
        print(f"Name:      {argv[3]}\nMediaType: application/vnd.oci.image.index.v1+json\n"
              f"Digest:    {REGISTRY_DIGEST}")
        return 0
    if argv[:1] == ["info"]:
        if "{{json .}}" in argv:
            gpu = os.environ.get("FAKE_DOCKER_GPU", "")
            print(json.dumps({"OperatingSystem": "Ubuntu 24.04 LTS",
                              "Runtimes": {"runc": {}, **({"nvidia": {}} if gpu == "runtime"
                                                         else {})},
                              "DiscoveredDevices": [{"Source": "cdi",
                                                     "ID": "nvidia.com/gpu=all"}]
                              if gpu == "cdi" else []}))
        else:
            print("Ubuntu 24.04 LTS")
        return 0
    if argv[:2] == ["image", "inspect"]:
        if "--format" in argv:
            print(json.dumps(CONFIG))
        return 0
    if argv[:1] == ["build"]:
        context(argv[-1])
        return 0
    if argv[:1] in (["pull"], ["stop"]):
        return 0
    if argv[:1] == ["run"]:
        return run(argv[1:])
    print(f"fake docker: {' '.join(argv)}?", file=sys.stderr)
    return 2


def context(path: str) -> None:
    """Список файлов контекста сборки в `FAKE_DOCKER_CONTEXT`."""
    out = os.environ.get("FAKE_DOCKER_CONTEXT")
    if out:
        root = Path(path)
        names = sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())
        Path(out).write_text(json.dumps(names), encoding="utf-8")


def run(argv: list) -> int:
    env = {"PATH": os.environ.get("PATH", "")}
    entrypoint = None
    index = 0
    while index < len(argv) and argv[index].startswith("--"):
        flag, joined, value = argv[index].partition("=")
        if flag in VALUED:
            if not joined:
                index += 1
                value = argv[index]
            if flag == "--env":
                key, _, val = value.partition("=")
                env[key] = val
            elif flag == "--entrypoint":
                entrypoint = value
        index += 1
    command = argv[index + 1:]
    if entrypoint:
        command = [entrypoint, *command]
    if not command:
        command = list(CONFIG["Cmd"])
    if command[0] == "python":
        command[0] = sys.executable
    os.chdir(os.environ["FAKE_DOCKER_ROOT"])
    os.execvpe(command[0], command, env)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
