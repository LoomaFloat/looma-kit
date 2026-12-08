"""Действия над сервисами, общие для CLI и MCP: результат — данными, а
не печатью, чтобы одно и то же показывать человеку и отдавать агенту."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path, PurePosixPath
from typing import Callable, Optional, Tuple

from loomafloat.client import Looma
from loomafloat.http import LoomaError
from loomafloat.pack import (ENGINE_MANIFEST, MANIFEST, PackError, ignored,  # noqa: F401
                             manifest_name, pack, pack_engine, patterns)

TEMPLATES = Path(__file__).with_name("templates")
#: Шаблоны в подсказках: `looma init --help`, MCP `looma_init`, отказ на чужое имя.
#: `telegram-bot` скрыт (реестр скрытого, раздел 5): по имени работает, но не предлагается.
SHOWN_TEMPLATES = ("hello", "assistant", "image-studio", "video-studio")
#: Шаблоны из примеров: код сервисов каталога лежит один раз, в `examples/<имя>`
#: репозитория. Сборка колеса кладёт эти папки в `templates/` пакета (pyproject.toml),
#: в клоне репозитория `looma init` берёт их прямо из `examples/`.
EXAMPLE_TEMPLATES = ("assistant", "image-studio", "video-studio")
EXAMPLES = Path(__file__).resolve().parent.parent / "examples"
#: Что остаётся в папке примера от запуска у себя и в заготовку не идёт: копия SDK,
#: секреты `looma dev`, данные и галереи без бакета (их же не берёт git).
LEFTOVERS = ("loomafloat", ".env", "data", "gallery", "videos")
#: Мусор в любой папке шаблона: кэш Python и служебный файл Finder.
JUNK = ("__pycache__", ".DS_Store")
#: Заготовка из примера не уносит страницу сервиса каталога: иначе `looma publish`
#: без правок отправит на модерацию её копию. Поэтому `looma init` у шаблона из
#: примера убирает имя площадки из заголовка страницы, не кладёт иконку, убирает
#: описание из `listing` (с комментарием о его абзацах), прячет поле `icon` в
#: подсказку и убирает строки манифеста о самом примере. Код примера остаётся как есть.
EXAMPLE_BRAND = " · Looma Float"
EXAMPLE_ONLY_FILES = ("icon.png",)
EXAMPLE_ONLY_COMMENTS = ("# Шаблон ", "# Имя примера занято",
                         "# Витрина сохраняет переносы строк")
ICON_HINT = "# icon: icon.png       # PNG, JPEG или WebP до 256 КБ"
#: Шаблону нужен SDK, поэтому копия ложится в проект: сервис собирается на
#: платформе без PyPI и без доступа к репозиторию. Метка в папке шаблона или
#: импорт SDK в его коде (`missing_sdk`, так у шаблонов из примеров).
VENDOR_MARKER = ".vendor-loomafloat"
VENDORED = ("__init__.py", "client.py", "config.py", "http.py")


class OpError(RuntimeError):
    """Действие не выполнить — словами."""


def templates() -> list:
    found = {p.name for p in TEMPLATES.iterdir() if p.is_dir()}
    found.update(t for t in EXAMPLE_TEMPLATES if (EXAMPLES / t).is_dir())
    return sorted(found)


def template_dir(template: str) -> Path:
    """Папка шаблона: в установленном пакете все шаблоны в `templates/`, в клоне
    репозитория шаблоны из примеров в `examples/`."""
    inside = TEMPLATES / template
    return inside if inside.is_dir() else EXAMPLES / template


def init(target: Path, template: str = "hello", name: Optional[str] = None) -> dict:
    if template not in templates():
        raise OpError(f"шаблона {template!r} нет; есть: {', '.join(SHOWN_TEMPLATES)}")
    source = template_dir(template)
    target = Path(target).resolve()
    if (target / MANIFEST).exists():
        raise OpError(f"в {target} уже есть {MANIFEST}")
    name = (name or target.name).lower()
    target.mkdir(parents=True, exist_ok=True)
    written = []
    example = template in EXAMPLE_TEMPLATES
    for path in sorted(source.rglob("*")):
        parts = path.relative_to(source).parts
        if parts[0] in LEFTOVERS or any(p in JUNK for p in parts) or path.suffix == ".pyc":
            continue  # следы запуска примера у себя и мусор в проект не нужны
        destination = target / path.relative_to(source)
        if path.is_dir():
            destination.mkdir(parents=True, exist_ok=True)
            continue
        if path.name == VENDOR_MARKER or (example and parts[0] in EXAMPLE_ONLY_FILES):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            shutil.copy2(path, destination)
        else:
            text = text.replace("{{name}}", name)
            if example:
                text = text.replace(EXAMPLE_BRAND, "")
            if parts == (MANIFEST,):
                # Имя сервиса новое: у шаблона из примера там стоит имя его сервиса в каталоге.
                text = re.sub(r"(?m)^name:.*$", lambda _m: f"name: {name}", text, count=1)
                if example:
                    text = _manifest_from_example(text)
            destination.write_text(text, encoding="utf-8")
        written.append(destination.relative_to(target).as_posix())
    if (source / VENDOR_MARKER).exists() or missing_sdk(target):
        written += vendor(target)
    return {"directory": str(target), "name": name, "template": template, "files": written}


def _manifest_from_example(text: str) -> str:
    """Манифест заготовки из манифеста примера: без строк о самом примере, без
    описания страницы сервиса (блок `description: |` целиком), поле `icon`
    подсказкой."""
    kept, block = [], None
    for line in text.splitlines(keepends=True):
        indent = len(line) - len(line.lstrip(" "))
        if block is not None:
            if not line.strip() or indent > block:
                continue                       # строка или пустая строка описания
            block = None
        stripped = line.strip()
        if stripped.startswith(EXAMPLE_ONLY_COMMENTS):
            continue
        if stripped == "description: |":
            block = indent
            continue
        if stripped == "icon: icon.png":
            line = " " * indent + ICON_HINT + "\n"
        kept.append(line)
    return "".join(kept)


def vendor(target: Path) -> list:
    """Свежая копия SDK в папке `loomafloat/` проекта: процессы импортируют её
    без установки пакета. Заменяет только модули SDK, остальное в папке не трогает."""
    sdk = Path(target) / "loomafloat"
    sdk.mkdir(parents=True, exist_ok=True)
    for module in VENDORED:
        shutil.copy2(Path(__file__).with_name(module), sdk / module)
    return [f"loomafloat/{module}" for module in VENDORED]


_IMPORTS_SDK = re.compile(r"^[ \t]*(?:from[ \t]+loomafloat\b|import[ \t]+loomafloat\b)", re.MULTILINE)


def missing_sdk(root: Path) -> bool:
    """Код импортирует loomafloat, а взять его процессу негде: копии в проекте
    нет, в зависимостях пакета тоже. Сборка на платформе такой релиз примет, а
    процесс упадёт на первом же import — так бывает, когда папку SDK удалили
    или забыли `looma sdk` в новом проекте."""
    root = Path(root)
    if (root / "loomafloat" / "__init__.py").exists():
        return False
    for name in ("requirements.txt", "pyproject.toml"):
        try:
            if "loomafloat" in (root / name).read_text(encoding="utf-8", errors="replace"):
                return False
        except OSError:
            pass
    rules = patterns(root)
    for top, dirs, names in os.walk(root):
        here = PurePosixPath(Path(top).relative_to(root).as_posix())
        dirs[:] = [d for d in dirs if not ignored(here / d, rules)]
        for name in names:
            if not name.endswith(".py") or ignored(here / name, rules):
                continue
            try:
                text = (Path(top) / name).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if _IMPORTS_SDK.search(text):
                return True
    return False


# ---------------------------------------------------------------- skills
#: Skills для агентов: с чего начать (looma), перенос проекта в сервис, работа с
#: сервисом, свой движок на видеокарте.
SKILLS = ("looma", "looma-port", "looma-apps", "looma-engine")

#: Куда агенты читают skills: (у пользователя, в проекте). Пути — из
#: документации агентов; `agents` — общий каталог открытого стандарта.
SKILL_DIRS = {
    "claude": ("~/.claude/skills", ".claude/skills"),
    "cursor": ("~/.cursor/skills", ".cursor/skills"),
    "codex": ("~/.agents/skills", ".agents/skills"),
    "agents": ("~/.agents/skills", ".agents/skills"),
    "copilot": ("~/.copilot/skills", ".github/skills"),
    "gemini": ("~/.gemini/skills", ".gemini/skills"),
}


def skills_root() -> Path:
    """Папка skills: в установленном пакете — рядом с модулями, в клоне
    репозитория — в его корне."""
    inside = Path(__file__).with_name("skills")
    return inside if inside.is_dir() else Path(__file__).resolve().parent.parent / "skills"


def skill_target(agent: str, project: Optional[Path] = None) -> Path:
    if agent not in SKILL_DIRS:
        raise OpError(f"агент {agent!r}: бывают {', '.join(SKILL_DIRS)}")
    user, local = SKILL_DIRS[agent]
    if project is not None:
        return Path(project).resolve() / local
    if agent == "claude" and os.environ.get("CLAUDE_CONFIG_DIR"):
        return Path(os.environ["CLAUDE_CONFIG_DIR"]) / "skills"
    return Path(user).expanduser()


def install_skills(agent: str, project: Optional[Path] = None,
                   names: tuple = SKILLS) -> list:
    """Скопировать skills туда, где агент их читает. Свою папку skill
    заменяет целиком (старые файлы справки не остаются), чужие не трогает."""
    target = skill_target(agent, project)
    source = skills_root()
    placed = []
    for name in names:
        if not (source / name / "SKILL.md").is_file():
            raise OpError(f"skill {name} не найден в {source}")
        destination = target / name
        if destination.exists():
            shutil.rmtree(destination)
        shutil.copytree(source / name, destination,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        placed.append(str(destination))
    return placed


# ------------------------------------------------------- Looma-версия проекта
def service_root(root: Path) -> Tuple[Path, bool]:
    """Папка сервиса: своя, если в ней `looma.yaml`, иначе Looma-версия проекта
    из `.looma/project` (`port.py`). Второе: взята ли Looma-версия."""
    from loomafloat import port

    return port.resolve(root)


def _when_text(ts) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else ""


def _files_text(rows: list, limit: int = 8) -> str:
    names = [r["file"] if isinstance(r, dict) else str(r) for r in rows]
    more = f" и ещё {len(names) - limit}" if len(names) > limit else ""
    return ", ".join(names[:limit]) + more


def port_lines(action: str, doc: dict) -> list:
    """Looma-версия проекта словами: `looma port init|status|sync`."""
    here = os.path.relpath(doc.get("project") or ".")
    lines = []
    if action == "init":
        lines.append(f"Looma-версия проекта: {here}, скопировано файлов: {doc['files']}.")
        lines.append("Исходник не меняется. Правки переноса, `looma dev` и `looma deploy` "
                     "делаются в Looma-версии.")
        if doc.get("git"):
            lines.append("У копии своя история git: первый коммит и ветка `original` хранят "
                         "исходник как был; `looma port sync` приносит его новые правки.")
        else:
            lines.append("git не найден: копия без истории, `looma port sync` недоступен.")
        if doc.get("local"):
            lines.append(f"Локальные файлы {', '.join(doc['local'])} скопированы для "
                         "`looma dev`, в историю и на площадку они не попадают.")
        if doc.get("skipped"):
            lines.append(f"Не скопированы: {_files_text(doc['skipped'])}. Если они нужны "
                         "сервису, им место в хранилище, а не в коде.")
        lines.append(f"Отчёт переноса: {os.path.relpath(doc['report'])}. Дальше: cd {here}")
        return lines
    if action == "status" and not doc.get("exists"):
        return ["Looma-версии нет: исходник не копировался. Завести: `looma port init`"]
    if action == "status":
        lines.append(f"Looma-версия: {here}, заведена {_when_text(doc.get('created_at'))}"
                     + (f", обновлена {_when_text(doc['synced_at'])}" if doc.get("synced_at")
                        else ""))
        if not doc.get("git"):
            lines.append("копия без истории git: сравнить с исходником нечем")
            return lines
        ported = doc.get("ported") or []
        lines.append(f"правки переноса: {len(ported)} файлов"
                     + (f" ({_files_text(ported)})" if ported else ""))
        if doc.get("uncommitted"):
            lines.append(f"не закоммичено в Looma-версии: {len(doc['uncommitted'])} файлов")
        changed = doc.get("source_changed") or []
        if changed:
            lines.append(f"исходник изменился с тех пор: {_files_text(changed)}. "
                         "Принести в Looma-версию: `looma port sync`")
        else:
            lines.append("исходник с тех пор не менялся")
        return lines
    changed = doc.get("changed") or []
    if not changed:
        return ["исходник не менялся: приносить нечего"]
    lines.append(f"из исходника пришло: {_files_text(changed)}")
    if doc.get("conflicts"):
        lines.append(f"конфликты слияния: {_files_text(doc['conflicts'])}. Разрешите их в "
                     f"{here} и закоммитьте")
    else:
        lines.append("слито в Looma-версию; проверьте сервис: `looma dev` или `looma deploy`")
    return lines


# ---------------------------------------------------------- оценка, проверка
def assess(root: Path) -> dict:
    """Оценка проекта скриптом skill looma-port: тем же, что агент запускает
    сам без установки CLI. Результат — данными и отчётом в Markdown."""
    root = Path(root)
    if not root.is_dir():
        raise OpError(f"нет папки {root}")
    script = skills_root() / "looma-port" / "scripts" / "assess.py"
    spec = importlib.util.spec_from_file_location("looma_assess", script)
    if spec is None or spec.loader is None:
        raise OpError(f"нет скрипта оценки: {script}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    report = module.assess(root)
    report["markdown"] = module.markdown(report)
    return report


_ICON = re.compile(r"^\s+icon:\s*['\"]?([^'\"#\s]+)", re.M)
_DOCKERFILE = re.compile(r"dockerfile:\s*['\"]?([^'\"},\s]+)")
ICON_MAX = 256 * 1024


def validate(looma: Optional[Looma], root: Path) -> dict:
    """Проверить проект перед релизом: манифест — на платформе (все ошибки
    сразу, модели — против тех, что отвечают), файлы — здесь: иконка,
    Dockerfile, архив, SDK. Без ключа — только то, что видно здесь."""
    root, _ = service_root(root)
    path = root / MANIFEST
    if not path.is_file():
        raise OpError(f"в {root} нет {MANIFEST}: черновик манифеста есть в отчёте `looma assess`")
    text = path.read_text(encoding="utf-8")
    problems, warnings, models = [], [], []
    icon = _ICON.search(text)
    if icon:
        file = root / icon.group(1)
        if not file.is_file():
            problems.append(f"listing.icon: нет файла {icon.group(1)}")
        elif file.suffix.lower() not in (".png", ".jpg", ".jpeg", ".webp"):
            problems.append("listing.icon: PNG, JPEG или WebP")
        elif file.stat().st_size > ICON_MAX:
            problems.append(f"listing.icon: {file.stat().st_size // 1024} КБ, можно до 256 КБ")
    if re.search(r"kind:\s*['\"]?docker\b", text):
        found = _DOCKERFILE.search(text)
        name = found.group(1) if found else "Dockerfile"
        if not (root / name).is_file():
            problems.append(f"runtime.dockerfile: нет файла {name}")
    try:
        _archive, files, _skipped = pack(root)
        archive = {"files": len(files), "bytes": len(_archive)}
    except PackError as exc:
        problems.append(str(exc))
        archive = None
    if missing_sdk(root):
        warnings.append("код импортирует loomafloat, а копии SDK в проекте нет: "
                        "`looma deploy` положит её сам (или `looma sdk`)")
    checked = None
    if looma is not None and looma.key:
        try:
            checked = looma.apps.check_manifest(text)
        except LoomaError as exc:
            # 404: проверки на площадке ещё нет. 403: площадка старой версии
            # просит для неё полное право manage, которого у ключа из
            # `looma login` нет. В обоих случаях манифест проверит релиз.
            if exc.status in (403, 404):
                warnings.append("площадка не проверила манифест без релиза: ошибки покажет "
                                "релиз (`looma deploy`)")
            else:
                raise
    else:
        warnings.append("без входа манифест на платформе не проверен: `looma login`")
    if checked:
        problems = list(checked.get("problems") or []) + problems
        warnings = list(checked.get("warnings") or []) + warnings
        models = checked.get("models") or []
    return {"ok": not problems, "problems": problems, "warnings": warnings, "models": models,
            "archive": archive, "directory": str(root)}


STATES = {"live": "на витрине", "pending": "ждёт модерации", "rejected": "не на витрине",
          "unlisted": "снята автором", "blocked": "закрыта модератором", "none": "не публиковалась"}


CHANNEL_NAMES = {"web": "веб", "api": "API", "mcp": "MCP", "telegram": "Telegram"}


def rubles(kopecks) -> str:
    return "—" if kopecks is None else f"{kopecks / 100:,.2f} ₽".replace(",", " ").replace(".", ",")


# ------------------------------------------------- свои модели в каталоге
ENTRY_STATES = {"ready": "отвечает", "starting": "поднимается", "cold": "спит",
                "unavailable": "не отвечает"}
#: Единицы цены модели: имя в CLI → поле API (копейки).
PRICE_UNITS = {"in": "price_in", "out": "price_out", "image": "price_image",
               "second": "price_second", "call": "price_call"}
_UNIT_TITLES = {"price_in": "вход", "price_out": "выход", "price_image": "за изображение",
                "price_second": "за секунду видео", "price_call": "за вызов"}
#: Единицы надбавки словами (`surcharge_text`).
UNIT_WORDS = {"price_in": "вход за 1M токенов", "price_out": "выход за 1M токенов",
              "price_image": "за изображение", "price_second": "за секунду видео",
              "price_call": "за вызов"}


class EntryError(OpError):
    """Команду о своей модели не выполнить: причина словами."""


def entry_form(entry: dict) -> str:
    """Вид модели: свои веса, модель с адаптером или движок автора."""
    recipe = entry.get("recipe") or {}
    if "/" in str(recipe.get("engine") or ""):
        return "движок"                 # запись на движке автора
    return "адаптер" if recipe.get("adapter") else "веса"


def entry_publication(entry: dict) -> str:
    if entry.get("visibility") == "public":
        return "опубликована"
    return {"pending": "на проверке", "rejected": "отклонена"}.get(entry.get("review") or "",
                                                                    "видите только вы")


def entry_price(entry: dict) -> str:
    """Цена модели словами."""
    price = entry.get("price") or {}
    parts = [f"{_UNIT_TITLES[unit]} {rubles(price[unit])}" for unit in _UNIT_TITLES
             if price.get(unit)]
    if not parts:
        return "бесплатно"
    tokens = " за 1M токенов" if price.get("price_in") or price.get("price_out") else ""
    return ", ".join(parts) + tokens


def entry_row(entry: dict) -> dict:
    """Запись коротко — для списка и для ИИ-агента."""
    recipe = entry.get("recipe") or {}
    row = {"id": entry["id"], "name": entry["label"], "form": entry_form(entry),
           "kind": (entry.get("passport") or {}).get("kind") or "text",
           "status": entry.get("status"), "publication": entry_publication(entry),
           "price": entry.get("price") or {}, "summary": entry.get("summary") or "",
           "repo": recipe.get("repo")}
    engine = str(recipe.get("engine") or "")
    if "/" in engine:
        row["engine"] = engine
        row["engine_version"] = recipe.get("engine_version")
    row["replicas"] = {"min": entry.get("min_replicas"), "max": entry.get("max_replicas"),
                       "running": len(entry.get("replicas") or [])}
    # Модель работает только на узлах своего владельца.
    row["own_nodes"] = list((entry.get("passport") or {}).get("contours") or []) == ["own"]
    if recipe.get("own_node"):
        row["node"] = recipe["own_node"]
    if topology_text(entry.get("topology")):
        # Движок с топологией: реплика из нескольких рангов, встаёт целиком.
        row["topology"] = entry["topology"]
    if entry.get("engine_update"):
        row["engine_update"] = entry["engine_update"]
    if entry.get("weights_update"):
        # Вышла новая версия весов: модель сама на неё не переходит.
        row["weights_update"] = entry["weights_update"]
    for name in ("note", "review_note"):
        if entry.get(name):
            row[name] = entry[name]
    # Шаг 4: имя по адресу весов, прежние имена и модель площадки на чужих весах.
    if entry.get("name") and entry["name"] != entry["label"]:
        row["name"] = entry["name"]
    if entry.get("aliases"):
        row["aliases"] = list(entry["aliases"])
    if entry.get("owner") == "platform":
        row["owner"] = "platform"
    return row


def price_of(pairs) -> dict:
    """`in=5 out=12.5` (рубли) → цена для API в копейках. Ноль единицу убирает."""
    price = {}
    for pair in pairs or []:
        unit, sep, value = str(pair).partition("=")
        if not sep or unit.strip() not in PRICE_UNITS:
            raise EntryError(f"{pair!r}: цена задаётся как единица=рубли; единицы: "
                             f"{', '.join(PRICE_UNITS)}")
        try:
            kopecks = round(float(value.replace(",", ".")) * 100)
        except ValueError:
            raise EntryError(f"{pair!r}: рубли числом, например out=12.5") from None
        if kopecks < 0:
            raise EntryError(f"{pair!r}: цена не бывает отрицательной")
        if kopecks:
            price[PRICE_UNITS[unit.strip()]] = kopecks
    return price


def recipe_of(pairs) -> dict:
    """`stages=2 dtype=bfloat16` → поля рецепта движка. Числа и да/нет читаются
    по виду, остальное идёт строкой."""
    recipe = {}
    for pair in pairs or []:
        key, sep, value = str(pair).partition("=")
        if not sep or not key.strip():
            raise EntryError(f"{pair!r}: параметр движка задаётся как имя=значение")
        value = value.strip()
        recipe[key.strip()] = (True if value.lower() == "true" else False
                               if value.lower() == "false" else int(value)
                               if re.fullmatch(r"-?\d+", value) else value)
    return recipe


def read_preset(path: Path) -> dict:
    """Настройка из файла JSON: `system`, `template`, `inputs`, `params` у
    текстовой модели; `prompt`, `inputs`, `params` у изображений и видео."""
    try:
        preset = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise EntryError(f"файл настройки {path} не прочитать: {exc.strerror or exc}") from None
    except ValueError as exc:
        raise EntryError(f"файл настройки {path} не JSON: {exc}") from None
    if not isinstance(preset, dict):
        raise EntryError(f"файл настройки {path}: нужен JSON-объект")
    return preset


def entry_payload(*, name: str, repo: str = "", engine: str = "", recipe: Optional[dict] = None,
                  base: str = "", adapter: str = "", summary: str = "", always: bool = False,
                  own: bool = False, node: str = "", weights: str = "",
                  from_recipe: str = "") -> dict:
    """Тело запроса на новую запись. Одно из: свои веса (`repo` или запись весов
    `weights`: `автор/веса[@версия]`), движок автора (`engine`), модель каталога с
    адаптером (`base` и `adapter`), модель из своего рецепта полей (`from_recipe`).
    Настройка поверх модели и граф ComfyUI это рецепты (`looma recipe add`)."""
    plain = bool(repo or weights) and not (base or from_recipe or own or node or "/" in engine)
    if not name and not plain:
        raise EntryError("как назвать модель? Имя: латиница, цифры, точка, дефис")
    if from_recipe:
        # Модель из своего рецепта полей: движок и поля из него.
        if base or adapter:
            raise EntryError("--recipe несёт движок и поля: --base и --adapter с ним не нужны")
        payload = {"name": name, "recipe": from_recipe, **({"summary": summary} if summary else {}),
                   **(recipe or {}), **({"repo": repo} if repo else {}),
                   **({"weights": weights} if weights else {})}
        if engine:
            payload["engine"] = engine
        if always or own or node:
            payload.update(min_replicas=1 if always else 0, max_replicas=1)
            if own:
                payload["contours"] = ["own"]
            if node:
                payload["own_node"] = node
        return payload
    if weights and (repo or base):
        raise EntryError("--weights называет запись весов, а в ней уже есть репозиторий: "
                         "--repo и --base с ним не нужны")
    # Движок автора (`автор/движок`) может работать и без весов.
    authored = "/" in engine and not base
    chosen = [bool(repo or weights) or authored, bool(base and adapter)]
    if sum(chosen) != 1 or (base and repo):
        raise EntryError("что добавить? --repo владелец/модель или --weights запись (веса "
                         "HuggingFace), --base модель --adapter адаптер или --engine "
                         "автор/движок. Настройка поверх модели и граф ComfyUI это рецепты: "
                         "`looma recipe add`")
    payload = {"name": name}
    if summary:
        payload["summary"] = summary
    payload.update(min_replicas=1 if always else 0, max_replicas=1)
    if own:
        payload["contours"] = ["own"]         # модель встаёт только на свои узлы автора
    if node:
        if "/" not in engine:
            raise EntryError("свой узел называют модели на движке автора (--engine автор/движок)")
        payload["own_node"] = node            # и только на этот свой узел
    if base:
        return {**payload, "base": base, "adapter": adapter}
    return {**payload, **(recipe or {}), **({"repo": repo} if repo else {}),
            **({"weights": weights} if weights else {}),
            **({"engine": engine} if engine else {})}


# --------------------------------------------------------------- ComfyUI
COMFY_GRAPH_LINE = re.compile(r"^graph:[ \t]*(?P<path>[^#\n]*?)[ \t]*(?:#.*)?$", re.M)
MAX_GRAPH_BYTES = 1024 * 1024
COMFY_KINDS = {"image": "изображения: общий запрос /v1/images, сервисы зовут через gpu:",
               "video": "видео: общий запрос /v1/videos, сервисы зовут через gpu:",
               "api": "своё API: /v1/run/<модель> и задания"}


def read_graph(path) -> dict:
    """Граф ComfyUI из файла: API-формат («Export (API)»), JSON-объект."""
    path = Path(path)
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise EntryError(f"граф {path} не прочитать: {exc.strerror or exc}") from None
    if len(raw) > MAX_GRAPH_BYTES:
        raise EntryError(f"граф {path.name} больше {MAX_GRAPH_BYTES // 1024} КБ")
    try:
        graph = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise EntryError(f"граф {path.name} не JSON") from None
    if isinstance(graph, dict) and "nodes" in graph and "links" in graph:
        raise EntryError(f"{path.name} сохранён в формате редактора, а нужен API-формат: в "
                         "ComfyUI меню Workflow → Export (API)")
    if not isinstance(graph, dict) or not graph:
        raise EntryError(f"{path.name}: граф в API-формате пишется JSON-объектом узлов")
    return graph


def read_comfy(path) -> dict:
    """Описание вызова рецепта-графа (`*.comfy.yaml`) и граф, на который оно
    ссылается: `{"engine": "comfyui", "description": текст, "graph": граф}`.
    Описание разбирает площадка; здесь из него берётся только путь к графу."""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise EntryError(f"описание {path} не прочитать: {exc.strerror or exc}") from None
    found = COMFY_GRAPH_LINE.search(text)
    if not found or not found.group("path").strip().strip("\"'"):
        raise EntryError(f"в {path.name} нет строки graph: путь к графу в API-формате, "
                         "например graph: workflow_api.json")
    graph = read_graph(path.parent / found.group("path").strip().strip("\"'"))
    return {"engine": "comfyui", "description": text, "graph": graph}


def _flow(value) -> str:
    """Значение описания в строку YAML: словарь и список — в одну строку, строки —
    в кавычках JSON (их YAML читает так же)."""
    if isinstance(value, dict):
        return "{" + ", ".join(f"{k}: {_flow(v)}" for k, v in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ", ".join(_flow(v) for v in value) + "]"
    return json.dumps(value, ensure_ascii=False)


def comfy_yaml(report: dict, graph_file: str) -> str:
    """Описание вызова рецепта-графа из разбора графа (`looma comfy inspect --write`)."""
    draft = report.get("draft") or {}
    lines = ["# Описание вызова рецепта-графа ComfyUI для Looma Float (looma comfy inspect).",
             "# Проверьте выход и входы. Файлы из ваших записей весов и общего списка уже",
             "# названы записью (entry). У весов с пустым repo назовите открытый репозиторий",
             "# HuggingFace и файл в safetensors: такой файл станет вашей записью весов.",
             "# Попробовать: looma recipe try <имя> --from <этот файл>",
             "# Сохранить рецептом: looma recipe add <имя> --from <этот файл>",
             f"graph: {_flow(graph_file)}"]
    if draft.get("extensions"):
        lines.append("# наборы узлов площадки, которыми граф пользуется")
        lines.append(f"extensions: {_flow(draft['extensions'])}")
    if draft.get("output"):
        lines.append(f"output: {_flow(draft['output'])}")
    else:
        lines.append("# output: {node: \"…\"}  # узел сохранения результата")
    inputs = draft.get("inputs") or {}
    lines.append("inputs:" if inputs else "inputs: {}")
    for name, about in inputs.items():
        lines.append(f"  {name}: {_flow(about)}")
    weights = draft.get("weights") or []
    lines.append("weights:" if weights else "weights: []")
    for item in weights:
        lines.append(f"  - {_flow(item)}")
    return "\n".join(lines) + "\n"


def comfy_set_lines(item: dict) -> list:
    """Набор узлов ComfyUI строками (`looma comfy sets`)."""
    lines = [f"{item['ref']}, версия {item.get('version')}: {item.get('title') or ''}".rstrip(": "),
             f"  узлов {len(item.get('nodes') or [])}"
             + (f"; сохраняют результат: {', '.join(f'{n} ({m})' for n, m in item['outputs'].items())}"
                if item.get("outputs") else "")]
    if item.get("folders"):
        lines.append(f"  свои папки весов: {', '.join(item['folders'])}")
    if item.get("suffixes"):
        lines.append(f"  ещё читает веса: {', '.join(item['suffixes'])}")
    if item.get("review") == "own":
        lines.append("  ваша версия без ревью: модель с ней встанет только на ваши узлы")
    return lines


def inspect_lines(report: dict) -> list:
    """Разбор графа строками для человека."""
    lines = [f"ComfyUI {report.get('comfyui')}: узлов в графе {report.get('nodes')}"]
    for item in report.get("extensions") or []:
        lines.append(f"набор узлов: {item['ref']}, версия {item.get('version')} "
                     f"(узлы графа: {', '.join(item.get('used') or [])})")
    if report.get("unknown"):
        lines.append(f"узлов нет ни в ядре, ни в наборах площадки: "
                     f"{', '.join(report['unknown'])}")
    for out in report.get("outputs") or []:
        media = {"image": "изображение", "video": "видео"}.get(out.get("media"), "не результат")
        lines.append(f"выход: узел {out['node']} ({out['class_type']}, {media})")
    for item in report.get("weights") or []:
        found = (f", из записи {item['entry']}" if item.get("entry") else
                 f", {item['repo']}/{item['file']}" if item.get("repo") else "")
        lines.append(f"вес: {item['folder']}/{item['name']} (узел {item['node']} "
                     f"{item['class_type']}, поле {item['field']}{found})")
    for name, about in (report.get("inputs") or {}).items():
        where = about.get("field") or "/".join(about.get("fields") or [])
        lines.append(f"вход {name}: узел {about['node']}, поле {where} ({about['type']})")
    kind = report.get("kind") or "api"
    lines.append(f"род модели: {kind}, {COMFY_KINDS.get(kind, '')}")
    for problem in report.get("problems") or []:
        lines.append(f"поправить: {problem}")
    return lines


# ------------------------------------------------------ черновики графов
#: Движок ComfyUI площадки: его расширения это наборы узлов.
COMFY_ENGINE = "looma/comfyui"


def is_comfy(engine) -> bool:
    """Движок — ComfyUI площадки (`looma/comfyui` или `comfyui`)."""
    return str(engine or "").strip().lower() in ("comfyui", COMFY_ENGINE)


def compute_state(doc: dict) -> str:
    """Где вызов сейчас, одной строкой: очередь, закачка весов, узел и шаг."""
    status = doc.get("status") or ""
    state = doc.get("state") or {}
    if status == "queued" or (status == "running" and state.get("status") == "queued"):
        return "в очереди"
    if status == "running":
        if state.get("phase"):
            return str(state["phase"])
        at = state.get("at") or {}
        if at.get("node"):
            return f"узел {at['node']}" + (f", шаг {at.get('value')} из {at['max']}"
                                           if at.get("max") else "")
        return "идёт" + (f", {doc['progress']}%" if doc.get("progress") is not None else "")
    if status == "succeeded":
        took = (doc.get("finished_at") or 0) - (doc.get("started_at") or 0)
        files = len((doc.get("result") or {}).get("outputs") or [])
        return f"готово{f' за {took} с' if doc.get('started_at') else ''}: файлов {files}"
    if status == "failed":
        error = doc.get("error")
        return f"ошибка: {error.get('message') if isinstance(error, dict) else error}"
    return {"cancelled": "снято"}.get(status, status)


#: Номер вызова черновика: у него граф берётся с площадки (`/v1/jobs/{id}/graph`).
DRAFT_ID = re.compile(r"^cmp_[0-9a-f]{8,64}$")


def graph_source(looma, ref: str, write: str = "") -> Tuple[dict, Optional[Path]]:
    """Граф для разбора: файл, номер вызова черновика (`cmp_…`) или рецепт-граф
    (`автор/рецепт[@версия]`); у вызова и рецепта граф берётся с площадки. С
    `write` граф ложится файлом рядом с черновиком описания (`cmp_….json`):
    описание ссылается на него. Ответ: граф и путь к файлу графа (у вызова без
    `write` — None)."""
    from_recipe = bool(RECIPE_REF.match(ref or "")) and not Path(ref).exists()
    if (DRAFT_ID.match(ref or "") or from_recipe) and not Path(ref).exists():
        graph = looma.recipes.graph(ref)["graph"] if from_recipe else looma.comfy.job_graph(ref)
        if not write:
            return graph, None
        stem = ref.replace("/", "-").replace("@", "-v") if from_recipe else ref
        target = Path(write).resolve().parent / f"{stem}.json"
        text = json.dumps(graph, ensure_ascii=False, indent=1) + "\n"
        if target.exists() and target.read_text(encoding="utf-8") != text:
            raise OpError(f"{target} уже есть и это другой граф: черновик не перезаписывает файл")
        target.write_text(text, encoding="utf-8")
        return graph, target
    return read_graph(ref), Path(ref)


def weight_ref(looma, ref: str) -> str:
    """Полное имя записи весов: `автор/веса`; без автора — своя (`веса` →
    `имя-автора/веса`). Версия после `@` сохраняется."""
    ref = str(ref or "").strip().strip("/")
    if not ref:
        raise OpError("какая запись весов? автор/веса или имя своей записи")
    if "/" in ref.partition("@")[0]:
        return ref
    handle = (looma.weights.view() or {}).get("handle") or ""
    if not handle:
        raise OpError(f"{ref}: назовите запись полностью, автор/веса (имя автора не задано)")
    return f"{handle}/{ref}"


WEIGHT_VISIBILITY = {"private": "видите только вы", "public": "открыта авторам"}
RECIPE_KINDS = {"preset": "настройка", "fields": "поля движка автора",
                "graph": "граф ComfyUI", "document": "документ"}
#: Итог проверки рецепта-документа движком (Д4 задания «рецепты и языки»).
CHECK_STATES = {"passed": "движок проверил", "refused": "движок отклонил",
                "unchecked": "не проверена", "form": "проверена только форма документа"}
#: Языки вызова модели словами и чем звать (`looma call`).
LANGUAGES = {"text": "чат (текст)", "image": "изображения (--image)",
             "video": "видео (--video)", "embedding": "эмбеддинги (--embed)",
             "rerank": "rerank (--rerank с --doc)", "api": "свой API (--path)"}
#: Рецепт по имени (`автор/рецепт[@версия]`), а не файл: граф берётся с площадки.
RECIPE_REF = re.compile(r"^[a-z0-9][a-z0-9-]{1,31}/[A-Za-z0-9][A-Za-z0-9._-]{1,62}(@\d+)?$")
RECIPE_STATES = {"draft": "сохранена", "pending": "на проверке", "approved": "одобрена",
                 "rejected": "отклонена"}


def version_state(item: dict) -> str:
    """Состояние версии рецепта по таблице справки: проба, сохранённая, на
    проверке, одобренная (отклонённая)."""
    status = item.get("status")
    if status == "draft" and item.get("saved") is False:
        return "проба"
    return RECIPE_STATES.get(status, status or "")


def attached_lines(made: dict, model: str, build: str) -> list:
    """Что сказать после `looma build attach` к общей модели: присоединена или
    уже была (ревью второго круга, п. 30)."""
    ref = made.get("build") or build
    if made.get("already"):
        return [f"сборка {ref} уже присоединена к модели {model}: вторая не нужна"]
    return [f"сборка {ref} присоединена к модели {model}: обычные вызовы идут и на неё, "
            "реплика поднимется по спросу",
            f"вызов на ней: `looma call {model} --build {ref}`"]


#: Расширение файла по типу ответа службы.
SUFFIXES = {"application/json": ".json", "text/plain": ".txt", "text/html": ".html",
            "text/csv": ".csv", "image/png": ".png", "image/jpeg": ".jpg",
            "image/webp": ".webp", "image/gif": ".gif", "image/avif": ".avif",
            "video/mp4": ".mp4", "video/webm": ".webm", "audio/mpeg": ".mp3",
            "audio/wav": ".wav", "application/zip": ".zip", "application/pdf": ".pdf"}


def out_path(out: str, job_id: str, data: bytes, content_type: str = ""):
    """Куда сохранить файл задания: в существующую папку — `<номер>.<расширение>`
    по типу ответа, иначе по началу файла; не папка — сам путь (ревью второго
    круга, п. 34; третьего, п. 20)."""
    from pathlib import Path

    target = Path(out)
    if not target.is_dir():
        return target
    known = SUFFIXES.get(str(content_type or "").split(";")[0].strip().lower())
    if known:
        return target / f"{job_id}{known}"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        suffix = ".png"
    elif data[:3] == b"\xff\xd8\xff":
        suffix = ".jpg"
    elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        suffix = ".webp"
    elif data[:4] == b"GIF8":
        suffix = ".gif"
    elif data[:4] == b"\x1aE\xdf\xa3":
        suffix = ".webm"
    elif data[4:8] == b"ftyp" and data[8:12] in (b"avif", b"avis"):
        suffix = ".avif"
    elif data[4:8] == b"ftyp" and data[8:12] in (b"heic", b"heix", b"mif1", b"msf1"):
        suffix = ".heic"
    elif data[4:8] == b"ftyp":
        suffix = ".mp4"
    else:
        suffix = ".bin"
    return target / f"{job_id}{suffix}"


def kind_of(looma, model: str) -> str:
    """Род модели или рецепта из каталога: chat, image, video, api; пусто —
    не нашли (тогда чат, как раньше)."""
    try:
        found = looma.models(model)
    except LoomaError:
        return ""
    exact = [m for m in found if str(m.get("id") or "").lower() == model.lower()]
    return str((exact or found or [{}])[0].get("kind") or "")


def kinds_of(looma, model: str) -> list:
    """Языки модели или рецепта из каталога (`kinds` в /v1/models); у прежнего
    сервера — один её род."""
    try:
        found = looma.models(model)
    except LoomaError:
        return []
    exact = [m for m in found if str(m.get("id") or "").lower() == model.lower()]
    row = (exact or found or [{}])[0]
    return list(row.get("kinds") or ([row["kind"]] if row.get("kind") else []))


def language_calls(kinds, model: str = "автор/модель") -> str:
    """Как звать модель на движке с этими языками (`looma engine try`):
    по адресам площадки на каждом языке и свой API, который есть всегда."""
    calls = {"text": f"чат `looma call {model} \"привет\"`",
             "image": f"изображения `looma call {model} --image \"описание\"`",
             "video": f"видео `looma call {model} --video \"описание\"`",
             "embedding": f"эмбеддинги `looma call {model} --embed \"текст\"`",
             "rerank": f"rerank `looma call {model} --rerank \"запрос\" --doc текст`"}
    parts = [calls[k] for k in kinds or () if k in calls]
    parts.append(f"свой API `looma call {model} --path /путь`")
    return "модель на нём зовут: " + "; ".join(parts)


def kinds_text(kinds) -> str:
    """Языки вызова словами: чем звать модель."""
    return ", ".join(LANGUAGES.get(k, k) for k in kinds or ())


def check_text(check: Optional[dict]) -> str:
    """Итог проверки версии рецепта-документа движком словами."""
    if not check:
        return ""
    state = CHECK_STATES.get(check.get("state"), check.get("state") or "")
    text = str(check.get("text") or "").strip()
    return state + (f": {text}" if text else "")


def read_document(path: str):
    """Документ рецепта из файла JSON (`looma recipe add --document`)."""
    target = Path(path).expanduser()
    if not target.is_file():
        raise OpError(f"{path}: файла документа нет")
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise OpError(f"{path}: не JSON ({exc}). Документ рецепта — JSON, который "
                      "понимает движок") from None


def document_files(pairs) -> dict:
    """`имя=путь` → файлы рецепта-документа: имя для движка → путь;
    `имя=sha256:…` — файл прежней версии без загрузки заново."""
    out = {}
    for pair in pairs or []:
        name, sep, value = str(pair).partition("=")
        if not sep or not name or not value:
            raise OpError(f"--file {pair}: имя=путь к файлу")
        if value.startswith("sha256:"):
            out[name] = {"sha256": value.removeprefix("sha256:")}
            continue
        if not Path(value).expanduser().is_file():
            raise OpError(f"--file {pair}: файла {value} нет")
        out[name] = value
    return out


def recipe_ref(looma, ref: str) -> str:
    """Полное имя рецепта: `автор/рецепт`; без автора — свой."""
    ref = str(ref or "").strip().strip("/")
    if not ref:
        raise OpError("какой рецепт? автор/рецепт или имя своего рецепта")
    if "/" in ref.partition("@")[0]:
        return ref
    handle = (looma.recipes.view() or {}).get("handle") or ""
    if not handle:
        raise OpError(f"{ref}: назовите рецепт полностью, автор/рецепт (имя автора не задано)")
    return f"{handle}/{ref}"


def upload_files(looma, pairs) -> dict:
    """`имя=путь` → файлы в хранилище площадки: имя для движка → номер файла."""
    out = {}
    for pair in pairs or []:
        name, sep, path = str(pair).partition("=")
        if not sep or not name.strip() or not path.strip():
            raise OpError(f"{pair!r}: файл задаётся как имя=путь")
        if not Path(path).is_file():
            raise OpError(f"{path}: файла нет")
        out[name.strip()] = looma.upload(path)["id"]
    return out


def recipe_where(item: dict) -> str:
    """Открыт ли рецепт другим авторам (содержимое видят и копируют)."""
    if item.get("visibility") == "public":
        return "открыт авторам"
    if item.get("status") == "pending":
        return "ждёт открытия авторам"
    if item.get("status") == "rejected":
        return f"авторам не открыт: {item.get('note')}"
    return "содержимое видите только вы"


def recipe_call(item: dict) -> str:
    """Кто зовёт рецепт по имени: публикация и её проверка."""
    call = item.get("call") or {}
    if not call.get("callable"):
        return "зовут модель из рецепта"
    if call.get("public"):
        if call.get("review") == "pending":
            return (f"опубликован, версия {call.get('pending_version')} на проверке, отвечает "
                    f"{call.get('live_version')}")
        return "опубликован: зовут все"
    if call.get("review") == "pending":
        return "на проверке перед публикацией"
    if call.get("review") == "rejected":
        return f"не опубликован: {call.get('review_note')}"
    return "зовёте только вы"


def surcharge_text(call: dict) -> str:
    """Надбавка рецепта словами; у графа ComfyUI своя цена за вызов."""
    price = (call or {}).get("price") or {}
    if list((call or {}).get("units") or []) == ["price_call"]:
        value = price.get("price_call") or 0
        return f"цена за вызов {value / 100:g} ₽" if value else "бесплатно"
    parts = [f"{UNIT_WORDS.get(unit, unit)} {value / 100:g} ₽" for unit, value in price.items()
             if value]
    return "надбавка " + ", ".join(parts) if parts else "без надбавки"


# ------------------------------------------------------------- сборки
def build_surcharge(surcharge: dict) -> str:
    """Надбавка автора сборки за закрепление словами."""
    parts = [f"{UNIT_WORDS.get(unit, unit)} {value / 100:g} ₽"
             for unit, value in (surcharge or {}).items() if value]
    return "надбавка за закрепление: " + ", ".join(parts) if parts else "без надбавки"


def _cards_word(count: int) -> str:
    tail = count % 100
    if 11 <= tail <= 14 or count % 10 in (0, 5, 6, 7, 8, 9):
        return f"{count} карт"
    return f"{count} карте" if count % 10 == 1 else f"{count} карты"


def topology_text(topology: Optional[dict]) -> str:
    """Топология движка строкой: сколько рангов, карт на ранг, как делятся
    веса. Пусто у реплики из одного ранга на одной карте: так работает любой
    движок без блока topology."""
    if not topology:
        return ""
    ranks = topology.get("ranks") or 1
    if isinstance(ranks, dict):
        low, high = int(ranks.get("min") or 1), int(ranks.get("max") or ranks.get("min") or 1)
    else:
        low = high = int(ranks)
    cards = int(topology.get("cards") or 1)
    if high <= 1 and cards <= 1:
        return ""
    parts = [f"рангов {low}" if low == high else f"рангов от {low} до {high}"]
    parts.append(f"по {_cards_word(cards)} на ранг" if cards > 1 else "по карте на ранг")
    if topology.get("weights") == "split":
        parts.append("веса делятся между рангами")
    elif topology.get("weights") == "whole":
        parts.append("веса целиком на каждом ранге")
    return ", ".join(parts)


def ranks_lines(ranks: Optional[dict]) -> list:
    """Раскладка рангов из проверки модели (`looma model check`): сколько
    рангов выбрано и почему, что встало на каждый. Имён чужих узлов в ответе
    площадки нет."""
    if not ranks:
        return []
    lines = []
    if ranks.get("why"):
        lines.append(f"  {ranks['why']}")
    need = ranks.get("need_gib")
    if need:
        lines.append(f"  на карту ранга нужно {need} ГиБ"
                     + (f" (веса {ranks['weights_gib']} ГиБ на всю реплику)"
                        if ranks.get("weights_gib") else ""))
    for row in ranks.get("rows") or []:
        if row.get("fits"):
            cards = row.get("cards")
            lines.append(f"  ранг {row['rank']}: встаёт"
                         + (f" на узле {row['node_id']}" if row.get("node_id") else "")
                         + (f", карт {cards}" if cards else ", на процессоре"))
        else:
            lines.append(f"  ранг {row['rank']}: не встаёт: {row.get('why') or 'нет узла'}")
    for note in ranks.get("notes") or []:
        lines.append(f"  {note}")
    return lines


def build_line(row: dict) -> str:
    """Сборка одной строкой: имя, из чего она, на каких картах, чья."""
    parts = []
    if row.get("kind") == "build":
        parts.append(f"{row.get('engine')}"
                     + (f"@{row['engine_version']}" if row.get("engine_version") else "")
                     + " + " + ", ".join(row.get("extensions") or []))
    elif not row.get("platform"):
        parts.append("движок автора")
    elif row.get("extensions"):
        parts.append("наборы узлов: " + ", ".join(row["extensions"]))
    if row.get("cancelled"):
        parts.append(f"отменена администратором: {row['cancelled']}")
    if row.get("cards"):
        parts.append(f"карты: {row['cards']}")
    if any((row.get("surcharge") or {}).values()):
        parts.append(build_surcharge(row["surcharge"]))
    if row.get("review") == "own":
        parts.append("без ревью, только ваши узлы")
    if topology_text(row.get("topology")):
        parts.append(topology_text(row["topology"]))
    models = row.get("models") or []
    if models:
        parts.append(f"моделей {len(models)}")
    head = row["ref"] + ("" if row.get("platform") else f" ({row.get('author')})")
    summary = f": {row['summary']}" if row.get("summary") else ""
    return head + summary + (" · " + " · ".join(parts) if parts else "")


def build_lines(row: dict) -> list:
    """Сборка подробно."""
    lines = [row["ref"] + (" (площадка)" if row.get("platform") else f" (автор {row.get('author')})")]
    if row.get("summary"):
        lines.append(f"  описание: {row['summary']}")
    if row.get("kind") == "build":
        lines.append(f"  движок: {row.get('engine')}"
                     + (f", версия {row['engine_version']}" if row.get("engine_version") else ""))
        lines.append(f"  расширения: {', '.join(row.get('extensions') or [])}")
    elif row.get("version"):
        lines.append(f"  версия движка: {row['version']}")
    elif row.get("extensions"):
        lines.append(f"  наборы узлов: {', '.join(row['extensions'])}")
    if row.get("cancelled"):
        lines.append(f"  отменена администратором: {row['cancelled']}")
    lines.append(f"  карты: {row.get('cards') or 'автор не указал'}")
    if topology_text(row.get("topology")):
        lines.append(f"  топология: {topology_text(row['topology'])}; вызовы принимает ранг 0")
    lines.append(f"  {build_surcharge(row.get('surcharge') or {})}")
    models = row.get("models") or []
    lines.append(f"  модели: {', '.join(models)}" if models else "  моделей на ней пока нет")
    if not row.get("cancelled"):
        # Закрепляют сборку, присоединённую к модели; отменённую не закрепляют.
        lines.append(f"  закрепить: build: {row['ref']} в шаге gpu: манифеста, "
                     f"`looma call <модель> --build {row['ref']}` (сборка присоединена к модели)")
    return lines


def made_text(item: dict) -> str:
    """Пометка записи, которую завёл сервис ключом человека."""
    made = item.get("made_by") or {}
    return f", сделано сервисом {made.get('title') or made.get('app')}" if made.get("app") else ""


#: Права сервиса в каталоге человека коротко (`looma access`).
RIGHTS_SHORT = {"catalog.draft": "рецепты, веса и модели в каталоге, вызовы черновиков",
                "catalog.publish": "публикация записей"}


def access_lines(rows: list) -> list:
    """Доступы сервисов к своему каталогу строками (`looma access`)."""
    if not rows:
        return ["сервисы не действуют в вашем каталоге: разрешение даётся на странице витрины, "
                "когда сервис его попросит"]
    lines = []
    for row in rows:
        rights = ", ".join(RIGHTS_SHORT.get(r.get("name"), r.get("title", ""))
                           for r in row.get("rights") or [])
        used = (time.strftime("%d.%m.%Y %H:%M", time.localtime(row["last_used_at"]))
                if row.get("last_used_at") else "ещё не было")
        lines.append(f"  {row['id']}  {row.get('title') or row.get('app')} ({row.get('slug')}): "
                     f"{rights}; разрешено {time.strftime('%d.%m.%Y', time.localtime(row['granted_at']))}"
                     f", последний раз {used}")
    lines.append("отозвать: `looma access revoke <номер>`; действует со следующего запроса")
    return lines


def recipe_lines(doc: dict) -> list:
    """Рецепты строками (`looma recipe`)."""
    mine, opened = doc.get("mine") or [], doc.get("open") or []
    lines = [f"свои рецепты: {len(mine)}"]
    if not mine:
        lines.append("  пока нет: `looma recipe add <имя> --base <модель> --preset файл.json`, "
                     "граф ComfyUI `looma recipe add <имя> --from граф.comfy.yaml`, "
                     "или копия открытого рецепта: `looma recipe copy автор/рецепт`")
    for item in mine:
        based = f", основано на {item['based_on']['ref']}" if item.get("based_on") else ""
        callable_ = (item.get("call") or {}).get("callable")
        models = "" if callable_ else "  " + (", ".join(item.get("models") or []) or "моделей нет")
        live = (item.get("call") or {}).get("live_version")
        answer = f"по имени отвечает {live}, свежая {item.get('version')} " \
            f"({version_state(item)})" if callable_ and live and live != item.get("version") \
            else f"версия {item.get('version')} ({version_state(item)})"
        lines.append(f"  {item['ref']}  {RECIPE_KINDS.get(item.get('kind'), item.get('kind'))} "
                     f"на {item.get('on')}  {answer}  {recipe_call(item)}; "
                     f"{recipe_where(item)}{based}{made_text(item)}{models}"
                     + (f"  «{item['summary']}»" if item.get("summary") else ""))
    lines.append("открытые рецепты авторов: " + (str(len(opened)) if opened else "пока нет"))
    for item in opened:
        lines.append(f"  {item['ref']}  {RECIPE_KINDS.get(item.get('kind'), item.get('kind'))} "
                     f"на {item.get('on')}  моделей {item.get('used_by') or 0}"
                     + (f"  {item['summary']}" if item.get("summary") else ""))
    if opened:
        lines.append("чужой рецепт: `looma recipe copy автор/рецепт`, копию зовут по вашему имени")
    return lines


def weight_content(item: dict) -> str:
    """Что лежит в записи: репозиторий целиком или файлы; у файлов графов
    ComfyUI их папка."""
    if item.get("whole"):
        return item.get("repo") or ""
    files = item.get("files") or []
    if len(files) == 1:
        folder = files[0].get("folder")
        return f"{item.get('repo')}/{files[0].get('path')}" + (f" (папка {folder})" if folder else "")
    folders = sorted({f["folder"] for f in files if f.get("folder")})
    return f"{item.get('repo')}, файлов {len(files)}" + (
        f" (папки {', '.join(folders)})" if folders else "")


def weight_records_lines(doc: dict) -> list:
    """Записи весов строками (`looma weights`)."""
    mine, opened = doc.get("mine") or [], doc.get("open") or []
    adapters = doc.get("adapters") or []
    lines = [f"свои веса: {len(mine)} из {doc.get('limit') or 100}"]
    if not mine:
        lines.append("  пока нет: `looma weights add владелец/репозиторий`, или заведите модель "
                     "с --repo: запись появится сама")
    for item in mine:
        state = (f"закрыта площадкой ({item['closed']})" if item.get("closed")
                 else WEIGHT_VISIBILITY.get(item.get("visibility"), item.get("visibility")))
        models = item.get("models") or []
        others = int(item.get("used_by") or 0) - len(models)
        used = ", ".join(models) + (f" и ещё {others}" if models and others > 0 else "") \
            if models else (f"моделей других авторов: {others}" if others > 0 else "моделей нет")
        lines.append(f"  {item['ref']}  {weight_content(item)}  {weights_size(item.get('bytes'))}  "
                     f"коммит {str(item.get('revision') or '')[:8]} (версия {item.get('version')})"
                     f"  {state}  {used}")
    lines.append("открытые веса авторов: " + (str(len(opened)) if opened else "пока нет"))
    for item in opened:
        lines.append(f"  {item['ref']}  {weight_content(item)}  {weights_size(item.get('bytes'))}"
                     f"  моделей {item.get('used_by') or 0}")
    if adapters:
        lines.append(f"адаптеры: {len(adapters)}")
        for item in adapters:
            lines.append(f"  {item['name']}  обучен на {item.get('base_model')}  "
                         f"{weights_size(item.get('bytes'))}")
    if mine or opened:
        lines.append("модель из записи: `looma model add --weights автор/веса` (модель зовётся "
                     "адресом весов)")
    if any(f.get("folder") for item in mine + opened for f in item.get("files") or []):
        # Файлы с папкой ComfyUI это веса графов: их видит черновик и редактор.
        lines.append("файл с папкой ComfyUI граф называет именем файла (при одинаковых именах "
                     "владелец/репозиторий/файл); запись весов в описание вызова впишет "
                     "`looma comfy inspect граф.json --write имя.comfy.yaml`")
    return lines


def weights_size(size) -> str:
    """Размер весов: сервер пишет 0, когда размера не знает."""
    return size_text(size or None)


def size_text(size) -> str:
    """Размер словами: байты, КБ, МБ или ГиБ (мелкий файл не «0 КБ»); размера
    нет — «размер неизвестен», пустой файл — «0 байт» (ревью третьего круга,
    п. 20)."""
    if size is None or size == "":
        return "размер неизвестен"
    size = int(size)
    if size <= 0:
        return "0 байт"
    if size >= 2 ** 30:
        return f"{size / 2 ** 30:.1f} ГиБ"
    if size >= 2 ** 20:
        return f"{size // 2 ** 20} МБ"
    if size >= 1024:
        return f"{size // 1024} КБ"
    return f"{size} байт"


# --------------------------------------------------------------- движки
LAYER_KINDS = {"engine": "движок", "extension": "расширение"}
LAYER_STATES = {"pending": "ждёт проверки", "approved": "одобрена", "rejected": "отклонена",
                "draft": "черновик"}
IMAGE_STATES = {"pending": "образ собирается", "approved": "образ собран",
                "rejected": "образ не собран"}


def fee_text(fee: Optional[dict]) -> str:
    """Доля автора движка словами; пусто — доли нет."""
    fee = fee or {}
    parts = []
    if fee.get("price_call"):
        parts.append(f"{rubles(fee['price_call'])} за вызов")
    if fee.get("price_in") or fee.get("price_out"):
        parts.append(f"вход {rubles(fee.get('price_in') or 0)}, выход "
                     f"{rubles(fee.get('price_out') or 0)} за 1M токенов")
    if fee.get("price_image"):
        parts.append(f"{rubles(fee['price_image'])} за изображение")
    if fee.get("price_second"):
        parts.append(f"{rubles(fee['price_second'])} за секунду видео")
    return "; ".join(parts)


def fee_of(pairs) -> dict:
    """`call=0.2`, `in=1 out=3`, `image=0.5`, `second=0.1` (рубли за вызов, за
    1M токенов, за изображение, за секунду видео) → доля автора движка в
    копейках. Модель на движке берёт долю в единицах того языка, на котором
    её позвали."""
    return price_of(pairs)


def code_lines(code: dict) -> list:
    """Код одобренной версии движка — строками: откуда, команда, файлы."""
    source = code.get("source") or {}
    if source.get("commit"):
        where = f"{source.get('repo')} @ {str(source.get('commit'))[:12]}"
    else:
        where = f"папка автора {source.get('upload') or ''}".strip()
        if source.get("origin"):
            where += f", ссылка автора {source['origin']} (площадка её не проверяет)"
    lines = [f"{code['ref']}: версия {code['number']}, {LAYER_KINDS.get(code.get('kind'), '')}",
             f"  источник: {where}"]
    if environment_text(code.get("environment")):
        lines.append(f"  окружение: {environment_text(code['environment'])}")
    environment = code.get("environment") or {}
    pinned = environment.get("kind") == "image" and environment.get("ref")
    if not code.get("files"):
        files = "  файлы: нет, код движка в образе"
    elif pinned:
        # Папку образа по отпечатку читает ревью рядом с образом, а узел
        # берёт только образ.
        files = "  файлы (по ним собран образ; на узел они не едут, код движка в образе):"
    else:
        files = "  файлы:"
    lines += [f"  команда: {' '.join(code.get('command') or []) or '—'}",
              f"  зависимости: {', '.join(code.get('requirements') or []) or 'нет'}", files]
    lines += [f"    {f['name']} ({f['size']} Б)" for f in code.get("files") or []]
    lines.append(f"  файл целиком: looma engine code {code['ref']} --file <путь>")
    return lines


def layer_lines(layer: dict) -> list:
    """Движок или расширение автора с версиями — строками для человека."""
    head = f"{layer['ref']}: {LAYER_KINDS.get(layer['kind'], layer['kind'])}"
    if layer.get("title"):
        head += f", «{layer['title']}»"
    head += ", открыт авторам" if layer.get("public") else ", виден только вам"
    lines = [head]
    if layer.get("earned"):
        lines.append(f"  начислено с начала месяца: {rubles(layer['earned'])}")
    for version in layer.get("versions") or []:
        source = version.get("source") or {}
        # Образ в песочнице площадки ревью не проходит: его версию одобряет сборка.
        states = IMAGE_STATES if version.get("form") == "image" else LAYER_STATES
        state = states.get(version["status"], version["status"])
        if version.get("review") == "own" and version["status"] == "approved":
            state = "без ревью, работает только на ваших узлах"
        origin = (f"коммит {str(source.get('commit') or '')[:12]}" if source.get("commit")
                  else f"из папки {source.get('upload') or ''}".strip())
        line = f"  версия {version['number']}: {state}, {origin}"
        if version.get("extends"):
            line += f", для движка {version['extends']}"
        if fee_text(version.get("fee")):
            line += f", доля: {fee_text(version.get('fee'))}"
        lines.append(line)
        if environment_text(version.get("environment")):
            lines.append(f"    окружение: {environment_text(version['environment'])}")
        if topology_text(version.get("topology")):
            lines.append(f"    топология: {topology_text(version['topology'])}")
        if version.get("memory_note"):
            lines.append(f"    память машины: {version['memory_note']}")
        if version.get("note"):
            lines.append(f"    {version['note']}" if version.get("form") == "image"
                         else f"    ревью: {version['note']}")
        for row in str(version.get("log") or "").splitlines()[-12:]:
            lines.append(f"      {row}")
    return lines


def model_price_text(model: dict) -> str:
    """Цена модели каталога строкой: за 1M токенов, изображение, секунду видео
    или вызов (рецепт-граф)."""
    parts = []
    if model.get("price_in") is not None or model.get("price_out") is not None:
        parts.append(f"вход {rubles(model.get('price_in') or 0)}, выход "
                     f"{rubles(model.get('price_out') or 0)} за 1M токенов")
    if model.get("price_image") is not None:
        parts.append(f"{rubles(model['price_image'])} за изображение")
    if model.get("price_second") is not None:
        parts.append(f"{rubles(model['price_second'])} за секунду видео")
    if model.get("price_call") is not None:
        parts.append(f"{rubles(model['price_call'])} за вызов")
    return (" · " + "; ".join(parts)) if parts else ""


def node_lines(node: dict) -> list:
    """Свой узел строками: состояние, карта, режим, работа, движки."""
    title = node.get("title") or ""
    head = node["node_id"] + (f" «{title}»" if title and title != node["node_id"] else "")
    if node.get("pending"):
        state = "ждёт подключения: команду ещё не запускали"
    elif not node.get("online"):
        state = "не на связи"
    elif not node.get("accepts_tasks"):
        state = "на связи, задач не берёт" + (f": {node['refusal']}" if node.get("refusal") else "")
    else:
        state = "на связи"
    lines = [f"{head}: {state}"]
    if node.get("online"):
        card = node.get("gpu_name") or node.get("device") or "без видеокарты"
        lines.append(f"  {card}, карт {node.get('gpus_free', 0)} из {node.get('gpus_total', 0)} "
                     f"свободно, памяти свободно {node.get('vram_free_gib', 0)} ГиБ, агент "
                     f"{node.get('agent_version') or '?'}")
    lines.append("  " + ("делится с сетью" if node.get("shared") else "работает только на вас"))
    accepts = node.get("accepts") or {}
    if accepts.get("own") is False:
        lines.append("  свой код без ревью не принимает (кабинет, «Узлы» → «Настройки»)")
    for work in node.get("work") or []:
        lines.append(f"  работает: {work.get('label') or work.get('kind')}"
                     + ("" if work.get("mine") else " (сеть)"))
    for engine in node.get("engines") or []:
        if engine.get("mine") or engine.get("fits"):
            lines.append(f"  движок {engine['ref']} v{engine.get('version')}: "
                         + ("встанет" if engine.get("fits") else
                            f"не встанет: {engine.get('refusal')}"))
    if node.get("accrued"):
        lines.append(f"  начислено с начала месяца: {rubles(node['accrued'])}")
    return lines


def income_lines(doc: dict) -> list:
    """Доход автора за период строками: всё вместе, сервисы, модели, движки, узлы."""
    out = []
    overall = doc.get("overall") or {}
    if overall:
        out.append(f"всего начислено {rubles(overall.get('accrued', 0))}, комиссия "
                   f"{rubles(overall.get('fee', 0))}, себестоимость "
                   f"{rubles(overall.get('cost', 0))}, итог {rubles(overall.get('net', 0))}")
    for app in doc.get("services") or []:
        out.append(f"сервис {app.get('app')}: начислено {rubles(app.get('accrued', 0))}, "
                   f"себестоимость {rubles(app.get('cost', 0))}, итог "
                   f"{rubles(app.get('net', 0))}, клиентов {app.get('clients', 0)}")
    compute = doc.get("compute") or {}
    for model in compute.get("models") or []:
        out.append(f"модель {model.get('model')}: вызовов {model.get('calls', 0)}, начислено "
                   f"{rubles(model.get('accrued', 0))}, время карт "
                   f"{rubles(model.get('cost', 0))}, итог {rubles(model.get('net', 0))}")
    for engine in compute.get("engines") or []:
        out.append(f"движок {engine.get('ref')}: вызовов {engine.get('calls', 0)}, доля "
                   f"{rubles(engine.get('accrued', 0))}")
    for node in compute.get("nodes") or []:
        out.append(f"узел {node.get('node_id')}: {node.get('hours', 0)} ч карт, начислено "
                   f"{rubles(node.get('accrued', 0))}")
    if not out:
        out.append("за этот период начислений нет")
    out.append("выплат пока нет: это учёт")
    return out


def job_lines(doc: dict) -> list:
    """Задание строками: состояние, ход, результат."""
    line = f"{doc.get('id')}: {doc.get('status')}"
    if doc.get("progress") is not None and doc.get("status") in ("queued", "running"):
        line += f", {doc['progress']}%"
    out = [line]
    detail = doc.get("detail") or {}
    if detail.get("engine"):
        out.append(f"  на сборке {detail['engine']}"
                   + (f", версия {detail['engine_version']}" if detail.get("engine_version")
                      else "")
                   + (f", рецепт {detail['recipe_ref']}" if detail.get("recipe_ref") else ""))
    if detail.get("graph"):
        out.append(f"  граф: {detail['graph']}")
    if detail.get("extensions"):
        out.append(f"  наборы узлов: {', '.join(detail['extensions'])}")
    state = doc.get("state") or {}
    if state.get("phase"):
        out.append(f"  сейчас: {state['phase']}")
    elif (state.get("at") or {}).get("node"):
        at = state["at"]
        out.append(f"  сейчас: узел {at['node']}"
                   + (f", шаг {at.get('value')} из {at['max']}" if at.get("max") else ""))
    if detail.get("model"):
        out.append(f"  {detail.get('model')} {detail.get('method') or ''} "
                   f"{detail.get('path') or ''}".rstrip())
    error = doc.get("error")
    if error:
        out.append(f"  ошибка: {error.get('message') if isinstance(error, dict) else error}")
    result = doc.get("result") or {}
    if doc.get("type") in ("image", "video"):
        # Задание изображения или видео: файл готов, размер в описании
        # задания (ревью второго круга, п. 34).
        if result:
            what = "изображение" if doc["type"] == "image" else "видео"
            out.append(f"  готово: {what}, {size_text(detail.get('bytes'))}")
    elif result:
        out.append(f"  ответ службы: {result.get('status')}, {size_text(result.get('bytes'))}, "
                   f"{result.get('content_type') or 'без типа'}")
    for item in result.get("outputs") or []:
        where = f"узел {item['node']}, " if item.get("node") else ""
        kind = " (просмотр)" if item.get("type") == "temp" else ""
        out.append(f"  файл {item['index']}: {where}{item.get('filename')}{kind}, "
                   f"{size_text(item.get('bytes'))}")
    return out


def environment_text(environment: Optional[dict]) -> str:
    """Окружение версии движка строкой: образ по отпечатку, образ в песочнице
    площадки, Python или без окружения. Пусто, если API его не назвал."""
    found = environment or {}
    kind = found.get("kind")
    if kind == "image":
        if not found.get("ref"):
            return (f"образ по {found.get('dockerfile') or 'Dockerfile'}, его собирает площадка "
                    "и запускает в песочнице на своих машинах")
        parts = [f"образ {found['ref']}"]
        if found.get("architectures"):
            parts.append("под " + ", ".join(found["architectures"]))
        if found.get("size"):
            parts.append(f"{int(found['size']) / 2**30:.1f} ГиБ")
        base = (found.get("base") or {}).get("ref")
        if base:
            parts.append(f"база {base}")
        return ", ".join(parts)
    if kind == "none":
        return "без окружения: команда в папке движка"
    if kind == "python":
        count = len(found.get("requirements") or [])
        return "Python узла" + (f" и пакеты pip ({count})" if count else ", без своих пакетов")
    return ""


#: Что нужно узлу под окружение движка; называется, когда модели некуда встать.
NODE_NEEDS = {
    "image": ("узел с Linux и агентом 0.1.73 или новее, запущенным обычной командой "
              "подключения; под образ с видеокартой нужен драйвер NVIDIA. На Mac и в "
              "Windows (WSL2) образ не запускается"),
    "none": "агент 0.1.73 или новее; подходят узлы на Linux, Windows (WSL2) и Mac",
    "python": ("агент 0.1.73 или новее, если в манифесте есть блок environment, ${ИМЯ} в "
               "команде или параметры pip в зависимостях (и в прежнем манифесте без блока); "
               "подходят узлы на Linux, Windows (WSL2) и Mac"),
}


def engine_environment(looma: Looma, ref: str, version=None) -> Optional[dict]:
    """Окружение версии движка автора: из каталога движков, иначе из своих
    версий. Без номера: версия, которую берёт каталог. Не нашлось или API не
    ответил: None, показ без окружения."""
    if "/" not in str(ref or ""):
        return None
    try:
        for item in looma.entries.engines().get("engines") or []:
            if item.get("id") == ref and (version is None or item.get("version") == version) \
                    and item.get("environment"):
                return item["environment"]
        for layer in looma.engines.mine().get("layers") or []:
            if layer.get("ref") != ref:
                continue
            for row in layer.get("versions") or []:
                if row.get("environment") and (
                        row.get("number") == version if version is not None
                        else row.get("status") == "approved"):
                    return row["environment"]
    except LoomaError:
        return None
    return None


def engine_archive(root: Path, *, own: bool, image_repo: str = "", arch=None,
                   say: Callable[[str], None] = print, build_tail: bool = False) -> dict:
    """Папка движка архивом для подачи (`looma engine try` и `submit`).

    Окружение `image` с Dockerfile: на своих узлах и на узлах сети образ
    работает по отпечатку, а собрать его узел не может. Поэтому образ здесь
    собирает `docker buildx` (`loomafloat/images.py`) из файлов подачи и
    отправляет в реестр автора, а в `looma-engine.yaml` архива вписывается
    `ref`; папка автора не меняется. Собирается, когда отпечатка нет или когда
    образ из `ref` собран не из нынешней папки (тег `src-…` не совпал), а
    реестр назван (`--image-repo`, у своего кода и `LOOMA_IMAGE_REPO`). Код на
    ревью с одним Dockerfile без `--image-repo` идёт прежним путём: образ
    собирает площадка и запускает в песочнице.

    Ответ: `data`, `kind`, `files` (что вошло), `image` (собранный образ или
    пусто), `notes` (что сказать автору после подачи), `warnings` (что уже
    сказано в `say` до подачи; MCP возвращает их в ответе). `build_tail`:
    последние строки неудачной сборки в тексте отказа, когда `say` их не
    показывает автору."""
    from loomafloat import images, ranks

    root = root.resolve()
    data, kind, files = pack_engine(root)
    out = {"data": data, "kind": kind, "files": files, "image": "", "notes": [],
           "warnings": []}

    def warn(text: str) -> None:
        say(text)
        out["warnings"].append(text)

    if kind != "engine":
        if image_repo:
            raise OpError("--image-repo: образ бывает у движка, у расширения его нет")
        return out
    text = (root / ENGINE_MANIFEST).read_text(encoding="utf-8")
    try:
        manifest = ranks.parse_manifest(text)
    except ranks.RanksError as exc:
        raise OpError(str(exc)) from None
    environment = manifest["environment"]
    if environment["kind"] != "image":
        if manifest["boxed"] and own:
            raise OpError("старый блок image на своих узлах не работает: опишите образ в "
                          "environment.image (ref готового образа или dockerfile, тогда kit "
                          "соберёт его здесь и отправит в ваш реестр)")
        if image_repo:
            raise OpError("--image-repo: окружение движка не image, собирать образ не из чего")
        return out
    ref, dockerfile = environment.get("ref") or "", environment.get("dockerfile") or ""
    try:
        if ref:
            images.check_ref(ref)
        if image_repo and not dockerfile:
            raise OpError("--image-repo: в environment.image нет dockerfile, собирать не по чему")
        repo = images.repo_of(image_repo, own=own)
    except images.ImageError as exc:
        raise OpError(str(exc)) from None
    if not dockerfile:
        return out
    if not (root / dockerfile).is_file():
        raise OpError(f"environment.image.dockerfile: в папке нет {dockerfile}")
    context = images.context_files(root, files, dockerfile)
    tag = images.source_tag(root, context)
    engine = manifest["name"] or "<движок>"
    if ref:
        ref_repo, ref_tag, _digest = images.split_ref(ref)
        base = images.from_only((root / dockerfile).read_text(encoding="utf-8",
                                                               errors="replace"))
        # Dockerfile из одной строки FROM того же образа ничего не добавляет:
        # образ из ref и есть он.
        current = ref_tag == tag or base == ref
        if current and arch is None and (not image_repo or ref_repo == repo or base == ref):
            if ref_tag == tag:
                say(f"образ из environment.image.ref собран из этой папки ({tag}): "
                    "сборка не нужна")
            return out
        if not repo:
            review = ("" if own else ", а ревью увидит Dockerfile и папку, которые с ним не "
                      "совпадают")
            if images.SOURCE_TAG.match(ref_tag):
                warn(f"образ из environment.image.ref собран из другой версии папки ({ref_tag}, "
                     f"а папка сейчас даёт {tag}): правки в него не попали, на узел уйдёт "
                     f"прежний образ{review}. Пересоберите: --image-repo {ref_repo}")
            else:
                warn(f"в подачу идёт образ из environment.image.ref как есть: правки "
                     f"{dockerfile} и файлов папки в него не попадают{review}. "
                     "Если вы их меняли, пересоберите образ: --image-repo "
                     f"ghcr.io/<вы>/{engine}")
            return out
    elif not own and not image_repo:
        out["notes"].append(
            "образ по одному Dockerfile собирает площадка и запускает в песочнице на своих "
            "машинах, одним рангом. Чтобы образ работал на узлах сети и с рангами, соберите "
            "его здесь: `looma engine submit <папка> --image-repo <реестр>/<движок>`")
        return out
    if not repo:
        raise OpError(
            f"на своих узлах образ запускается по отпечатку, а собрать его по {dockerfile} "
            "узел не может. Назовите реестр, куда kit отправит образ: --image-repo "
            f"ghcr.io/<вы>/{engine} (или переменная {images.REPO_ENV}), войдя в него "
            "`docker login`. Или соберите образ сами (например, в GitHub Actions) и впишите "
            "environment.image.ref: имя@sha256:…")
    try:
        images.ready()
        targets = images.arches(arch)
        slow = images.emulated(targets)
        if slow:
            say(f"сборка под {', '.join(slow)} на этой машине идёт через эмуляцию: образ с "
                "CUDA или компиляцией собирается десятки минут. Быстрее собрать в CI "
                "(GitHub Actions с push в реестр) и вписать готовый ref")
        if not own and len(targets) > 1:
            say(f"ревью читает каждую сборку образа ({', '.join(targets)}): собирайте только "
                "те архитектуры, на которых движок нужен")
        say(f"образ собирается по {dockerfile} под "
            f"{', '.join('linux/' + a for a in targets)} и уходит в {repo}:{tag}; в сборку "
            "идут только файлы подачи, без .env, .git и того, что в .loomaignore")
        built = images.build_push(root, dockerfile, repo, tag, targets, files=context, say=say)
        changed = images.with_ref(text, built)
    except images.ImageError as exc:
        message = str(exc)
        if build_tail and exc.tail:
            message += "\nпоследние строки сборки:\n" + "\n".join(exc.tail)
        raise OpError(message) from None
    if ranks.parse_manifest(changed)["environment"].get("ref") != built:
        raise OpError(f"образ {built} собран, но вписать его в {ENGINE_MANIFEST} не вышло: "
                      f"впишите environment.image.ref: \"{built}\" сами и подайте снова")
    data, kind, files = pack_engine(root, manifest=changed)
    out.update(data=data, files=files, image=built)
    say(f"образ {built} в реестре; в подаче он вписан в environment.image.ref, папка не "
        "изменилась")
    note = images.visibility_note(repo)
    if note:
        # До подачи: закрытый образ площадка отклонит, и автор должен знать
        # почему, ещё не прочитав отказ.
        warn(note)
    out["notes"].append(f"чтобы не собирать образ заново на каждую подачу, впишите в "
                        f"{ENGINE_MANIFEST}: environment.image.ref: \"{built}\". После правок "
                        "папки подавайте снова с --image-repo: kit сверит тег образа с папкой "
                        "и соберёт новый")
    return out


def find_layer(looma: Looma, name: str) -> dict:
    doc = looma.engines.mine()
    wanted = {name, f"{doc.get('handle') or ''}/{name}"}
    found = next((layer for layer in doc["layers"] if layer["ref"] in wanted), None)
    if found is None:
        raise EntryError(f"движка или расширения {name!r} у вас нет: свои видны в "
                         "`looma build list`")
    return found


def find_entry(looma: Looma, name: str) -> dict:
    entry = looma.entries.find(name)
    if entry is None:
        # Настройка, заведённая моделью до перехода, теперь рецепт с тем же
        # именем: цена, публикация и удаление у него.
        try:
            recipe = looma.recipes.get(name) if "/" in str(name) else None
        except LoomaError:
            recipe = None
        if recipe and recipe.get("mine"):
            ref = recipe.get("ref") or name
            raise EntryError(f"{ref} теперь рецепт, а не модель: цена `looma recipe set {ref} "
                             f"--price …`, публикация `looma recipe publish {ref}`, убрать "
                             f"`looma recipe rm {ref}`")
        raise EntryError(f"модели {name!r} у вас нет: `looma model list` покажет свои")
    return entry


def add_entry(looma: Looma, payload: dict, handle: str = "") -> dict:
    """Завести запись. Имя автора задаётся один раз, перед первой записью."""
    known = looma.entries.mine().get("handle") or ""
    if handle and known and handle != known:
        raise EntryError(f"имя автора уже задано: {known}. Оно не меняется")
    # Модель на весах HuggingFace зовётся адресом весов: имя автора ей не нужно.
    plain = bool(payload.get("repo") or payload.get("weights")) and not any(
        payload.get(k) for k in ("base", "graph", "recipe", "contours", "own_node")) \
        and "/" not in str(payload.get("engine") or "")
    if not known:
        if handle:
            looma.entries.set_handle(handle)
        elif not plain:
            raise EntryError("сначала задайте имя автора, с него начинаются имена ваших "
                             "моделей: `looma model name <имя>`")
    return looma.entries.create(payload)


def stats_lines(doc: dict) -> list:
    """Статистика сервиса — строками для человека."""
    t = doc["totals"]
    channels = ", ".join(f"{CHANNEL_NAMES.get(k, k)} {v}" for k, v in doc["channels"].items() if v)
    lines = [f"{doc['app']} — за {doc['days']} дн.",
             f"  запросы: {t['requests']}" + (f" ({channels})" if channels else ""),
             f"  клиенты: всего {t['clients']}, новых {t['new_clients']}, "
             f"заходили {t['active_clients']}"]
    if doc["events"]:
        lines.append("  события: " + "; ".join(
            f"{e['title'] or e['name']} {e['quantity']} (клиентов: {e['clients']})"
            for e in doc["events"]))
    for m in doc["models"]:
        parts = [f"вызовы {m['calls']}"]
        if m["tokens_in"] or m["tokens_out"]:
            parts.append(f"токены {m['tokens_in']}/{m['tokens_out']}")
        if m["images"]:
            parts.append(f"изображения {m['images']}")
        if m["video_seconds"]:
            parts.append(f"видео {m['video_seconds']} с")
        lines.append(f"  {m['model']}: {', '.join(parts)}, {rubles(m['cost'])}")
    lines.append(f"  себестоимость: {rubles(t['cost'])} по текущему прайсу")
    if t.get("unpriced"):
        lines.append(f"  нет в прайсе (не посчитаны): {', '.join(t['unpriced'])}")
    if t.get("dev_model_calls"):
        lines.append(f"  looma dev: вызовы моделей {t['dev_model_calls']}")
    if doc["top_clients"]:
        lines.append("  самые активные: " + "; ".join(
            f"{c['client']} — событий {c['events']}, вызовов {c['model_calls']}"
            for c in doc["top_clients"][:5]))
    return lines


def listing_state(doc: dict) -> dict:
    """Карточка в маркетплейсе — коротко: что видно в каталоге, что ждёт,
    чем кончилась последняя модерация."""
    versions = doc.get("versions") or []
    decided = next((v for v in versions if v["status"] in ("approved", "rejected")), None)
    state = doc.get("state", "none")
    if state == "listed":
        # «listed» без одобренной версии — ещё не в каталоге.
        state = "live" if doc.get("live_version") else ("pending" if doc.get("pending")
                                                        else "rejected")
    out = {"app": doc.get("app"), "state": state, "in_catalog": state == "live",
           "live_version": doc.get("live_version"), "pending": doc.get("pending"),
           "url": doc.get("url"), "reason": doc.get("reason") or None}
    if decided:
        out["last_decision"] = {"version": decided["number"], "status": decided["status"],
                                "reason": decided.get("reason") or None}
    return out


def deploy(looma: Looma, root: Path, *, app: Optional[str] = None, promote: bool = False,
           wait: bool = True, on_progress: Optional[Callable[[str], None]] = None) -> dict:
    """Упаковать, собрать релиз, дождаться; не собрался — хвост лога релиза."""
    say = on_progress or (lambda text: None)
    root, switched = service_root(root)
    if switched:
        say(f"Looma-версия проекта: {root}")
    name = app or manifest_name(root)
    if not name:
        raise OpError(f"какой сервис? Нет имени в {root / MANIFEST} и не указано app")
    vendored = missing_sdk(root)
    if vendored:
        vendor(root)
        say("код импортирует loomafloat, а копии SDK в проекте не было: положил её в "
            "loomafloat/, как `looma sdk`")
    warnings = []
    try:
        checked = looma.apps.check_manifest((root / MANIFEST).read_text(encoding="utf-8"))
    except (LoomaError, OSError):
        checked = None              # старая платформа: ошибки покажет релиз
    if checked and not checked.get("ok"):
        raise OpError(f"{MANIFEST}: " + "; ".join(checked.get("problems") or []))
    for warning in (checked or {}).get("warnings") or []:
        warnings.append(warning)
        say(f"внимание: {warning}")
    archive, files, skipped = pack(root)
    say(f"{name}: {len(files)} файлов, {len(archive) / 1024:.0f} КБ")
    created = False
    if looma.apps.find(name) is None:
        looma.apps.create(name)
        created = True
        say(f"заведён сервис {name}")
    release = looma.apps.release(name, archive)
    number = release["number"]
    result = {"app": name, "release": number, "created": created, "files": len(files),
              "skipped_links": skipped, "vendored_sdk": vendored, "warnings": warnings,
              "status": "building", "directory": str(root)}
    if not wait:
        return result
    say(f"релиз {number} собирается…")
    started = time.monotonic()
    info = looma.apps.wait_release(name, number,
                                   on_poll=lambda _i: say(f"релиз {number} ещё собирается"))
    result.update(status=info["status"], build_seconds=round(time.monotonic() - started))
    if info["status"] != "ready":
        result["error"] = info.get("error") or ""
        result["log_tail"] = "\n".join(looma.apps.release_log(name, number).splitlines()[-40:])
        return result
    urls = looma.apps.get(name).get("urls") or {}
    result["staging_url"] = urls.get("staging", "")
    if promote:
        looma.apps.promote(name, number)
        result["prod_url"] = urls.get("prod", "")
        result["promoted"] = True
    return result


def check(url: str, *, path: str = "/", timeout: float = 150.0) -> dict:
    """Запрос к адресу сервиса — проверка после записи. Спящий веб
    просыпается первым запросом, поэтому ждём щедро."""
    return _probe(url.rstrip("/") + "/" + path.lstrip("/"), timeout=timeout)


def check_app(looma: Looma, app: str, environment: str = "staging", path: str = "/",
              timeout: float = 150.0) -> dict:
    """Запрос к вебу сервиса через API владельца: доходит до процесса и при
    `access: clients`, где гость получил бы страницу входа. Будит спящий веб.
    Шлюз, сертификат и вход витрины так не проверить — для них `check` по
    публичному адресу."""
    query = "?looma_environment=staging" if environment == "staging" else ""
    target = looma.apps._url(app, "preview") + "/" + path.lstrip("/") + query
    result = _probe(target, timeout=timeout, headers={"Authorization": f"Bearer {looma.key}"})
    result.update(url=f"{environment}:{'/' + path.lstrip('/')}", via="owner")
    return result


def _probe(target: str, *, timeout: float, headers: Optional[dict] = None) -> dict:
    started = time.monotonic()
    request = urllib.request.Request(target, headers={"User-Agent": "loomafloat-check",
                                                      **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as answer:
            status, body = answer.status, answer.read(2000)
    except urllib.error.HTTPError as exc:
        status, body = exc.code, exc.read(2000) or b""
    except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
        return {"url": target, "ok": False, "status": 0,
                "error": str(getattr(exc, "reason", exc)),
                "seconds": round(time.monotonic() - started, 1)}
    return {"url": target, "ok": 200 <= status < 400, "status": status,
            "seconds": round(time.monotonic() - started, 1),
            "body": body.decode(errors="replace")}


def app_url(looma: Looma, app: str, environment: str) -> str:
    url = (looma.apps.get(app).get("urls") or {}).get(environment) or ""
    if not url:
        raise OpError("адреса нет: у платформы не настроен домен сервисов")
    return url


__all__ = ["NODE_NEEDS", "OpError", "SKILLS", "SKILL_DIRS", "app_url", "assess", "check",
           "check_app", "deploy", "engine_archive", "engine_environment", "environment_text",
           "init",
           "install_skills", "skills_root", "templates", "validate", "LoomaError"]
