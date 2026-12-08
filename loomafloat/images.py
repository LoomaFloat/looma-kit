"""Образ движка на машине автора: сборка по Dockerfile с отправкой в реестр
автора, отпечаток образа в манифесте подачи и запуск образа у себя.

На своих узлах и на узлах сети образ работает по отпечатку
(`environment.image.ref: имя@sha256:…`). Собрать образ на узле нельзя: сборщику
нужны права, которых у программы узла нет. Поэтому Dockerfile собирает
`docker buildx` автора (`looma engine try`, `looma engine submit --image-repo`):
образ уходит в реестр автора, а в `looma-engine.yaml` подачи вписывается его
отпечаток. Папка автора при этом не меняется.

Реестр площадка и узлы читают без входа, поэтому образ должен быть открытым.

Контекст сборки: временная папка ровно с теми файлами, что уходят в подачу
(`pack.engine_files`), Dockerfile и `.dockerignore`. `.env`, `.git` и всё из
`.loomaignore` в открытый образ не попадают, даже при `COPY . .`. Тег образа
`src-…` считается по этим файлам: по нему kit узнаёт, собран ли образ из `ref`
из нынешней папки.

`looma engine run` запускает образ у себя так же, как узел: сеть хоста, файлы
образа только для чтения, запись в `/tmp`, `/work` и постоянный каталог
`/cache`, переменные договора, карты задачи под номерами с нуля.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence

Say = Callable[[str], None]

#: Архитектуры узлов, под которые собирается образ.
ARCHES = ("amd64", "arm64")
#: Репозиторий образа: `[реестр/]путь`, строчными, как требуют реестры и площадка.
REPO = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}(:[0-9]{1,5})?(/[a-z0-9][a-z0-9._-]{0,127}){1,8}$")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
#: Образ по отпечатку, как его принимает площадка (`engine_manifest.IMAGE_REF`).
IMAGE_REF = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}(:[0-9]{1,5})?"
                       r"(/[a-z0-9][a-z0-9._-]{0,127}){0,8}"
                       r"(:[A-Za-z0-9_][A-Za-z0-9._-]{0,127})?@sha256:[0-9a-f]{64}$")
#: Образ, собранный здесь для `looma engine run --build`.
LOCAL_TAG = re.compile(r"^looma-local/[a-z0-9][a-z0-9._-]{0,127}:src-[0-9a-f]{12}$")
#: Тег, который kit ставит образу по содержимому папки.
SOURCE_TAG = re.compile(r"^src-[0-9a-f]{12}$")
#: Манифест в тег не входит: в нём меняется сам `ref`.
MANIFEST_FILE = "looma-engine.yaml"
#: Переменная с реестром для `looma engine try`, если флаг `--image-repo` не назван.
REPO_ENV = "LOOMA_IMAGE_REPO"
#: Где образ видит свой постоянный каталог и рабочую папку, как на узле.
CACHE_MOUNT, WORK_MOUNT = "/cache", "/work"
#: Сколько последних строк сборки показывать в отказе.
TAIL = 30


class ImageError(RuntimeError):
    """Образ не собрать, не отправить или не запустить: словами для автора.
    `tail`: последние строки сборки без секретов, если она не удалась."""

    def __init__(self, message: str, tail: Optional[List[str]] = None) -> None:
        super().__init__(message)
        self.tail = list(tail or [])


def check_ref(ref: str) -> str:
    """Образ по отпечатку в том виде, как его примет площадка; иначе отказ.
    Так в `docker pull` и `docker run` не попадёт ничего, кроме имени образа."""
    if not IMAGE_REF.match(ref or ""):
        raise ImageError(f"environment.image.ref {ref!r}: нужен образ по отпечатку вида "
                         "ghcr.io/anna/solver@sha256:<64 знака>, имя строчными, тег перед "
                         "@ можно оставить")
    return ref


def split_ref(ref: str) -> tuple:
    """`(репозиторий, тег, отпечаток)` образа по отпечатку; тега нет: пусто."""
    name, _, digest = ref.partition("@")
    head, slash, last = name.rpartition("/")
    if ":" in last:
        last, _, tag = last.partition(":")
    else:
        tag = ""
    return f"{head}{slash}{last}", tag, digest


# ------------------------------------------------------------ сборка
def arches(values: Optional[Iterable[str]]) -> List[str]:
    """Архитектуры сборки из `--arch`: `amd64`, `arm64`, через запятую или
    повтором, с приставкой `linux/` или без неё. Не названы: amd64, как у
    большинства узлов."""
    found: List[str] = []
    for value in values or []:
        for part in str(value).split(","):
            arch = part.strip().lower().removeprefix("linux/")
            if not arch:
                continue
            if arch not in ARCHES:
                raise ImageError(f"--arch {part.strip()}: образ собирается под "
                                 f"{' или '.join(ARCHES)}")
            if arch not in found:
                found.append(arch)
    return found or ["amd64"]


def repo_of(flag: str = "", *, own: bool, env: Optional[Dict[str, str]] = None) -> str:
    """Репозиторий для образа по Dockerfile: из `--image-repo`, у своего кода
    без ревью ещё из `LOOMA_IMAGE_REPO`. Пусто: не назван."""
    env = os.environ if env is None else env
    value = (flag or (env.get(REPO_ENV, "") if own else "")).strip()
    if value.startswith(("https://", "http://")):
        value = value.split("://", 1)[1]
    value = value.rstrip("/")
    if value and ("@" in value or ":" in value.rsplit("/", 1)[-1]):
        raise ImageError(f"--image-repo {value}: нужен репозиторий без тега и отпечатка, "
                         "например ghcr.io/anna/solver; тег kit ставит сам")
    if value and not REPO.match(value):
        raise ImageError(f"--image-repo {value}: репозиторий вида ghcr.io/anna/solver или "
                         "anna/solver (Docker Hub), строчными буквами")
    return value


def registry_of(repo: str) -> str:
    """Реестр репозитория: первая часть, если в ней точка или двоеточие, иначе Docker Hub."""
    head, _, rest = repo.partition("/")
    return head if rest and ("." in head or ":" in head or head == "localhost") \
        else "docker.io"


def source_tag(root: Path, files: Sequence[str]) -> str:
    """Тег образа по содержимому контекста сборки: те же файлы дают тот же
    тег. Манифест не входит: в нём меняется `ref`, а не образ."""
    digest = hashlib.sha256()
    for name in sorted(files):
        if name == MANIFEST_FILE:
            continue
        digest.update(name.encode() + b"\0")
        digest.update(hashlib.sha256((root / name).read_bytes()).digest())
    return f"src-{digest.hexdigest()[:12]}"


def ready(which: Callable[[str], Optional[str]] = shutil.which) -> None:
    """Есть ли docker с buildx: без них Dockerfile здесь не собрать."""
    if which("docker") is None:
        raise ImageError("на этой машине нет docker: образ по Dockerfile собирает docker "
                         "buildx. Поставьте Docker (https://docs.docker.com/get-docker/) "
                         "или соберите образ в CI (например, GitHub Actions с push в реестр) "
                         "и впишите готовый отпечаток в environment.image.ref")
    done = _quiet(["docker", "buildx", "version"])
    if done.returncode != 0:
        raise ImageError("нет docker buildx: образ под linux/amd64 собирается им. Поставьте "
                         "плагин buildx (https://docs.docker.com/build/install-buildx/) или "
                         "соберите образ в CI и впишите отпечаток в environment.image.ref")


def emulated(targets: Sequence[str], machine: str = "") -> List[str]:
    """Архитектуры, которые эта машина соберёт только через эмуляцию."""
    here = (machine or platform.machine()).lower()
    native = {"x86_64": "amd64", "amd64": "amd64", "arm64": "arm64", "aarch64": "arm64"}.get(here)
    return [arch for arch in targets if native and arch != native]


def context_files(root: Path, files: Sequence[str], dockerfile: str) -> List[str]:
    """Что идёт в контекст сборки: файлы подачи, Dockerfile и `.dockerignore`
    (общий и свой у Dockerfile), если они есть."""
    found = list(dict.fromkeys(files))
    extra = [dockerfile, ".dockerignore", f"{dockerfile}.dockerignore"]
    for name in extra:
        path = root / name
        if name not in found and path.is_file() and not path.is_symlink():
            found.append(name)
    return found


def build_context(root: Path, files: Sequence[str], dockerfile: str, dest: Path) -> Path:
    """Временная папка для сборки: копии `context_files`, права на исполнение
    сохраняются. Dockerfile вне папки движка не берётся."""
    base = root.resolve()
    target = (base / dockerfile).resolve()
    if base not in target.parents or not target.is_file():
        raise ImageError(f"environment.image.dockerfile: {dockerfile} не файл в папке движка")
    for name in context_files(base, files, dockerfile):
        source = base / name
        if source.is_symlink() or not source.is_file():
            continue
        copy = dest / name
        copy.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, copy)
    return dest


def build_push(root: Path, dockerfile: str, repo: str, tag: str, targets: Sequence[str], *,
               files: Sequence[str], say: Say) -> str:
    """Собрать образ по Dockerfile папки движка под `targets` из контекста
    `build_context`, отправить его в `repo:tag` и вернуть
    `repo:tag@sha256:…`. Строки сборки идут в `say`."""
    target = f"{repo}:{tag}"
    with tempfile.TemporaryDirectory(prefix="looma-build-") as tmp:
        metadata = Path(tmp) / "metadata.json"
        context = build_context(root, files, dockerfile, Path(tmp) / "context")
        argv = ["docker", "buildx", "build",
                "--platform", ",".join(f"linux/{arch}" for arch in targets),
                "--file", str(context / dockerfile), "--tag", target, "--push",
                # Без аттестаций: в реестре лежит сам образ, а его описание
                # площадка и узел читают без лишних записей.
                "--provenance=false", "--sbom=false",
                "--progress=plain", "--metadata-file", str(metadata), str(context)]
        code, tail = stream(argv, say)
        if code != 0:
            raise ImageError(_build_refusal(tail, repo, targets), [scrub(t) for t in tail])
        # Отпечаток берётся у реестра: его узлы и спросят. Отчёт сборки
        # запасной: в нём бывает отпечаток настроек образа, а не его описания.
        digest = registry_digest(target) or _metadata_digest(metadata)
    if not digest:
        raise ImageError(f"образ {target} отправлен, но его отпечаток не прочитать: "
                         f"`docker buildx imagetools inspect {target}` покажет его, впишите "
                         "в environment.image.ref")
    return f"{target}@{digest}"


def _build_refusal(tail: List[str], repo: str, targets: Sequence[str]) -> str:
    text = "\n".join(tail).lower()
    if any(word in text for word in ("unauthorized", "denied", "authentication required",
                                     "requested access to the resource")):
        return (f"реестр {registry_of(repo)} не принял образ: войдите в него "
                f"(`docker login {registry_of(repo)}`) и проверьте, что репозиторий {repo} "
                "ваш")
    if "multi-platform build is not supported" in text or "multiple platforms feature" in text:
        return (f"этот построитель docker не собирает под несколько архитектур "
                f"({', '.join(targets)}): создайте свой, `docker buildx create --use`, или "
                "соберите под одну (--arch amd64)")
    if "cannot connect to the docker daemon" in text or "is the docker daemon running" in text:
        return "Docker не отвечает: запустите его (Docker Desktop или служба docker)"
    return "образ не собрался: причина в последних строках сборки"


#: Что похоже на секрет в строках сборки: значение после имени, токены
#: известных служб, пароль в адресе.
_SECRET_VALUE = re.compile(r"(?i)((?:token|password|passwd|secret|api[_-]?key|access[_-]?key|"
                           r"authorization)[\w-]*[\"']?\s*[=:]\s*[\"']?"
                           r"(?:bearer\s+|basic\s+)?)[^\s\"',]+")
_SECRET_BEARER = re.compile(r"(?i)(\bbearer\s+)[A-Za-z0-9._~+/=-]{8,}")
_SECRET_TOKEN = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_\w{16,}|"
                           r"hf_[A-Za-z0-9]{16,}|glpat-[\w-]{16,}|sk-[A-Za-z0-9_-]{16,}|"
                           r"AKIA[0-9A-Z]{16}|xox[abprs]-[\w-]{10,})\b")
_SECRET_URL = re.compile(r"(://)[^/\s:@]+:[^/\s@]+@")


def scrub(line: str) -> str:
    """Строка сборки без того, что похоже на секрет."""
    line = _SECRET_URL.sub(r"\1***@", line)
    line = _SECRET_TOKEN.sub("***", line)
    line = _SECRET_VALUE.sub(r"\1***", line)
    return _SECRET_BEARER.sub(r"\1***", line)


def from_only(text: str) -> str:
    """Образ из Dockerfile, в котором только `FROM образ` (и комментарии):
    такой Dockerfile ничего не добавляет, собирать по нему нечего. Иначе пусто."""
    found = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if found or parts[0].upper() != "FROM" or len(parts) != 2:
            return ""
        found = parts[1]
    return found


def _metadata_digest(path: Path) -> str:
    try:
        found = json.loads(path.read_text())
    except (OSError, ValueError):
        return ""
    if not isinstance(found, dict):
        return ""
    for value in ((found.get("containerimage.descriptor") or {}).get("digest"),
                  found.get("containerimage.digest")):
        if DIGEST.fullmatch(str(value or "")):
            return str(value)
    return ""


def registry_digest(target: str) -> str:
    """Отпечаток образа в реестре по тегу (`docker buildx imagetools inspect`);
    пусто, если реестр не ответил."""
    done = _quiet(["docker", "buildx", "imagetools", "inspect", target], timeout=120)
    found = re.search(r"^Digest:\s+(sha256:[0-9a-f]{64})", done.stdout or "", re.M)
    return found.group(1) if done.returncode == 0 and found else ""


def visibility_note(repo: str) -> str:
    """Подсказка про открытость образа там, где реестр закрывает его сам."""
    if registry_of(repo) == "ghcr.io":
        return ("ghcr.io создаёт пакет закрытым, а площадка и узлы берут образ без входа: "
                "откройте пакет один раз (GitHub → Packages → пакет → Package settings → "
                "Change visibility → Public)")
    return ""


# ------------------------------------------------------------ манифест
_ENVIRONMENT = re.compile(r"^environment\s*:(.*)$")
_IMAGE = re.compile(r"^(\s+)image\s*:(.*)$")
_REF_LINE = re.compile(r"^(\s+ref\s*:\s*)(.*?)(\s*#.*)?$")


def with_ref(text: str, ref: str) -> str:
    """Текст `looma-engine.yaml` с `ref` в `environment.image`: прежний ref
    заменяется, нет его: добавляется. Остальные строки и комментарии
    остаются как были."""
    quoted = f'"{ref}"'
    lines = text.splitlines(keepends=True)
    start = next((i for i, line in enumerate(lines) if _ENVIRONMENT.match(line.rstrip("\r\n"))),
                 None)
    if start is None:
        raise ImageError("в looma-engine.yaml нет блока environment")
    head = _ENVIRONMENT.match(lines[start].rstrip("\r\n"))
    if _code(head.group(1)):
        lines[start] = _flow_with_ref(lines[start], quoted, nested=True)
        return "".join(lines)
    index = None
    for i in range(start + 1, len(lines)):
        raw = lines[i].rstrip("\r\n")
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        if not raw[0].isspace():
            break
        if _IMAGE.match(raw):
            index = i
            break
    if index is None:
        raise ImageError("в блоке environment нет image")
    found = _IMAGE.match(lines[index].rstrip("\r\n"))
    if _code(found.group(2)):
        lines[index] = _flow_with_ref(lines[index], quoted, nested=False)
        return "".join(lines)
    own = len(found.group(1))
    child, ref_at = "", None
    for i in range(index + 1, len(lines)):
        raw = lines[i].rstrip("\r\n")
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip())
        if indent <= own:
            break
        child = child or raw[:indent]
        if _REF_LINE.match(raw):
            ref_at = i
    if ref_at is not None:
        old = _REF_LINE.match(lines[ref_at].rstrip("\r\n"))
        ending = lines[ref_at][len(lines[ref_at].rstrip("\r\n")):]
        lines[ref_at] = f"{old.group(1)}{quoted}{old.group(3) or ''}{ending}"
    else:
        lines.insert(index + 1, f"{child or found.group(1) + '  '}ref: {quoted}\n")
    return "".join(lines)


def _code(text: str) -> str:
    """Значение без комментария."""
    return re.sub(r"(^|\s)#.*$", "", text).strip()


def _flow_with_ref(line: str, quoted: str, *, nested: bool) -> str:
    """`{…}` строки с `ref`: у всего блока (`environment: {image: {…}}`) или у
    одного образа (`image: {…}`)."""
    if nested:
        found = re.search(r"image\s*:\s*\{", line)
    else:
        found = re.search(r"\{", line)
    if found is None:
        raise ImageError("environment.image записан строкой, но без {…}: впишите ref сами")
    start = found.end()
    end = line.find("}", start)
    if end < 0:
        raise ImageError("environment.image: незакрытая {…}: впишите ref сами")
    inner = line[start:end]
    if re.search(r"(^|,)\s*ref\s*:", inner):
        inner = re.sub(r"((?:^|,)\s*ref\s*:\s*)[^,}]*", lambda m: m.group(1) + quoted, inner,
                       count=1)
    else:
        inner = f"ref: {quoted}" + (f", {inner.strip()}" if inner.strip() else "")
    return line[:start] + inner + line[end:]


# ------------------------------------------------------------ у себя
def host_network_refusal(system: str = "") -> str:
    """Почему образ здесь не запустить с сетью хоста; пусто, если можно.
    Служба образа слушает 127.0.0.1, а ранги ходят в канал на 127.0.0.1: и
    то и другое работает, только когда сеть контейнера общая с машиной."""
    system = system or sys.platform
    if system == "darwin" or system.startswith("win"):
        return ("Docker на macOS и Windows держит контейнеры в своей виртуальной машине: "
                "сети этой машины у них нет, и служба образа на 127.0.0.1 отсюда недоступна. "
                "Образ у себя запускается на Linux с Docker Engine; иначе проверка на своём "
                "узле: `looma engine try`")
    done = _quiet(["docker", "info", "--format", "{{.OperatingSystem}}"], timeout=30)
    if done.returncode != 0:
        return "Docker не отвечает: запустите его (служба docker)"
    if "docker desktop" in (done.stdout or "").lower():
        return ("Docker Desktop держит контейнеры в своей виртуальной машине: сети этой машины "
                "у них нет, и служба образа на 127.0.0.1 отсюда недоступна. Образ у себя "
                "запускается с Docker Engine; иначе проверка на своём узле: "
                "`looma engine try`")
    return ""


def pull(image: str, *, say: Say) -> None:
    """Скачать образ по отпечатку, если его здесь ещё нет."""
    check_ref(image)
    if _quiet(["docker", "image", "inspect", image], timeout=60).returncode == 0:
        return
    say(f"образ {image} скачивается: первый раз это долго")
    code, _tail = stream(["docker", "pull", image], say)
    if code != 0:
        raise ImageError(f"образ {image} не скачался: причина в строках выше; закрытый "
                         "реестр: `docker login`, но узлы его так не возьмут")


def build_local(root: Path, dockerfile: str, tag: str, *, files: Sequence[str],
                say: Say) -> str:
    """Собрать образ по Dockerfile под эту машину, без отправки в реестр, из
    того же контекста, что и для реестра."""
    if not LOCAL_TAG.match(tag):
        raise ImageError(f"тег {tag!r} не похож на тег kit")
    with tempfile.TemporaryDirectory(prefix="looma-build-") as tmp:
        context = build_context(root, files, dockerfile, Path(tmp) / "context")
        code, tail = stream(["docker", "build", f"--file={context / dockerfile}",
                             f"--tag={tag}", str(context)], say)
    if code != 0:
        raise ImageError("образ не собрался: причина в строках сборки выше",
                         [scrub(t) for t in tail])
    return tag


def docker_gpus() -> bool:
    """Видит ли Docker здесь карты NVIDIA: рантайм nvidia или устройства CDI
    `nvidia.com/gpu` в `docker info`."""
    done = _quiet(["docker", "info", "--format", "{{json .}}"], timeout=30)
    try:
        info = json.loads(done.stdout or "") if done.returncode == 0 else {}
    except ValueError:
        info = {}
    if not isinstance(info, dict):
        return False
    if any("nvidia" in str(name).lower() for name in (info.get("Runtimes") or {})):
        return True
    devices = info.get("DiscoveredDevices") or []
    return any("nvidia.com/gpu" in json.dumps(item) for item in devices)


def config_of(image: str) -> dict:
    """Чем запускается образ: ENTRYPOINT, CMD, WORKDIR и ENV из его настроек."""
    done = _quiet(["docker", "image", "inspect", "--format", "{{json .Config}}", image],
                  timeout=60)
    try:
        found = json.loads(done.stdout or "") if done.returncode == 0 else None
    except ValueError:
        found = None
    if not isinstance(found, dict):
        raise ImageError(f"настройки образа {image} не прочитать: `docker image inspect "
                         f"{image}`")
    env: Dict[str, str] = {}
    for entry in found.get("Env") or []:
        name, _, value = str(entry).partition("=")
        if name:
            env[name] = value
    return {"entrypoint": [str(p) for p in found.get("Entrypoint") or []],
            "cmd": [str(p) for p in found.get("Cmd") or []],
            "workdir": str(found.get("WorkingDir") or ""), "env": env}


def cache_dir(name: str) -> Path:
    """Постоянный каталог движка у себя: веса переживают перезапуск, как на узле."""
    base = os.environ.get("XDG_CACHE_HOME", "").strip() or str(Path.home() / ".cache")
    path = Path(base) / "looma" / "engines" / (name or "engine")
    path.mkdir(parents=True, exist_ok=True)
    return path


def inner_env() -> Dict[str, str]:
    """Переменные постоянного каталога движка, как их ставит узел образу вне
    песочницы: кэш весов Hugging Face и свой кэш движка в `/cache`."""
    hub = f"{CACHE_MOUNT}/huggingface"
    return {"LOOMA_CACHE_DIR": CACHE_MOUNT, "HF_HOME": hub, "HF_HUB_CACHE": f"{hub}/hub",
            "HUGGINGFACE_HUB_CACHE": f"{hub}/hub"}


#: PATH ранга, если образ его не задал, как на узле.
DEFAULT_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


def run_argv(image: str, *, name: str, command: List[str], env: Dict[str, str], workdir: str,
             work: Path, cache: Path, cards: Optional[List[str]], gpus: bool) -> List[str]:
    """`docker run` одного ранга. `command` пуст: ENTRYPOINT и CMD образа.
    `gpus`: дать карты; `cards`: какие именно. Значения флагов идут через
    `=`, образ только по отпечатку или тегу kit: значение из манифеста или
    настроек образа не станет флагом docker."""
    if not (IMAGE_REF.match(image) or LOCAL_TAG.match(image)):
        raise ImageError(f"образ {image!r}: нужен образ по отпечатку (имя@sha256:…)")
    argv = ["docker", "run", "--rm", f"--name={name}", "--network=host",
            # Файлы образа только для чтения, как на узле; писать можно в /tmp,
            # рабочую папку и постоянный каталог.
            "--read-only", "--tmpfs=/tmp:exec",
            f"--volume={work}:{WORK_MOUNT}", f"--volume={cache}:{CACHE_MOUNT}",
            f"--workdir={workdir}"]
    if hasattr(os, "getuid"):
        # Как на узле, не root; файлы в рабочей папке и кэше остаются автору.
        argv.append(f"--user={os.getuid()}:{os.getgid()}")
    if gpus and cards:
        # Номер в кавычках: иначе запятая между картами делит само значение.
        argv.append(f'--gpus="device={",".join(cards)}"')
    elif gpus:
        argv.append("--gpus=all")
    for key, value in env.items():
        argv.append(f"--env={key}={value}")
    if command:
        argv += [f"--entrypoint={command[0]}", image, *command[1:]]
    else:
        argv.append(image)
    return argv


def stop(name: str) -> None:
    """Остановить контейнер ранга; уже остановленный не ошибка."""
    _quiet(["docker", "stop", "--time", "10", name], timeout=30)


# ------------------------------------------------------------ docker
def stream(argv: List[str], say: Say) -> tuple:
    """Запустить команду, отдавая её строки в `say`. Ответ: (код, хвост строк)."""
    tail: List[str] = []
    try:
        proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, errors="replace")
    except FileNotFoundError:
        raise ImageError(f"нет команды {argv[0]}") from None
    assert proc.stdout is not None
    for raw in proc.stdout:
        line = raw.rstrip()
        say(line)
        tail = (tail + [line])[-TAIL:]
    return proc.wait(), tail


def _quiet(argv: List[str], timeout: float = 30) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(argv, capture_output=True, text=True, errors="replace",
                              timeout=timeout)
    except FileNotFoundError:
        return subprocess.CompletedProcess(argv, 127, "", f"нет команды {argv[0]}")
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(argv, 124, "", "нет ответа")


__all__ = ["ARCHES", "IMAGE_REF", "ImageError", "REPO_ENV", "arches", "build_context",
           "build_local", "build_push", "DEFAULT_PATH", "cache_dir", "check_ref", "config_of",
           "context_files", "docker_gpus", "emulated", "from_only", "host_network_refusal",
           "inner_env", "pull", "registry_digest", "ready", "registry_of", "repo_of",
           "run_argv", "scrub", "source_tag", "split_ref", "stop", "stream",
           "visibility_note", "with_ref"]
