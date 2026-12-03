"""Looma-версия проекта в папке `.looma/` рядом с исходником автора.

Перенос на площадку (skill looma-port, движок looma-engine) правит код
проекта. Исходник автора при этом не меняется: правки идут в копии
`.looma/project`, у которой своя история git. Первый коммит копии и ветка
`original` хранят исходник таким, каким он был; `looma port sync` приносит
новые правки исходника в Looma-версию слиянием.

    проект/
      .looma/
        .gitignore      «*»: git исходника эту папку не видит
        origin.json     откуда и когда взята копия
        LOOMA_PORT.md   отчёт переноса (пишет агент)
        project/        Looma-версия: правки, `looma dev`, `looma deploy`

Площадка папку `.looma` не упаковывает (`pack.DEFAULT_IGNORE`), оценка её не
читает. Без git копия делается так же, только без истории и без `sync`.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path, PurePosixPath
from typing import Dict, List, Optional, Tuple

from loomafloat.ops import OpError
from loomafloat.pack import MANIFEST, ignored

WORKSPACE = ".looma"
PROJECT = "project"
ORIGIN = "origin.json"
REPORT = "LOOMA_PORT.md"
#: Ветка копии с исходником, каким он был при копии и при каждом `sync`.
BRANCH = "original"
#: Файлы больше этого не копируются: веса, датасеты, архивы. Сервису они
#: нужны из хранилища, а не из кода.
MAX_FILE = 50 * 1024 * 1024
#: Что не копируется: окружения, кэши, история других систем контроля версий.
SKIP = (".git", ".hg", ".svn", "node_modules", ".venv", "venv", "__pycache__",
        ".pytest_cache", ".mypy_cache", ".ruff_cache", ".DS_Store", "*.pyc", ".next",
        ".idea", ".vscode", WORKSPACE)
#: Локальные файлы с секретами для `looma dev`: копируются, но в историю
#: копии не входят и площадке не уходят.
LOCAL = (".env", ".env.*")
EXCLUDE = "\n".join(("# looma-kit: не копируется в Looma-версию и не входит в её историю",
                     *(f"/{WORKSPACE}/" if p == WORKSPACE else p for p in SKIP), *LOCAL)) + "\n"


class PortError(OpError):
    """Looma-версию не завести или не обновить: словами для автора."""


# ------------------------------------------------------------------ git
def has_git() -> bool:
    return shutil.which("git") is not None


def _git(*args: str, cwd: Optional[Path] = None, env: Optional[Dict[str, str]] = None,
         stdin: Optional[str] = None, check: bool = True) -> subprocess.CompletedProcess:
    full = {**os.environ, "GIT_TERMINAL_PROMPT": "0", **(env or {})}
    done = subprocess.run(["git", *args], cwd=str(cwd) if cwd else None, env=full,
                          input=stdin, capture_output=True, text=True)
    if check and done.returncode != 0:
        raise PortError(f"git {args[0] if args else ''}: "
                        f"{(done.stderr or done.stdout).strip() or done.returncode}")
    return done


def _out(*args: str, **kw) -> str:
    return _git(*args, **kw).stdout.strip()


def _identity(repo: Path) -> List[str]:
    """Коммиты копии от имени автора; если git не знает, кто он, то от looma-kit."""
    extra = []
    if not _git("config", "user.name", cwd=repo, check=False).stdout.strip():
        extra += ["-c", "user.name=Looma Float"]
    if not _git("config", "user.email", cwd=repo, check=False).stdout.strip():
        extra += ["-c", "user.email=looma-kit@localhost"]
    return extra


# --------------------------------------------------------------- где что
def root_of(path: Path) -> Path:
    """Папка исходника: та же, или та, в чьей `.looma/project` мы стоим."""
    path = Path(path).resolve()
    for place in (path, *path.parents):
        if place.name == PROJECT and place.parent.name == WORKSPACE:
            return place.parent.parent
    return path


def project_of(source: Path) -> Path:
    return Path(source) / WORKSPACE / PROJECT


def resolve(root: Path) -> Tuple[Path, bool]:
    """Папка сервиса для `deploy`, `validate`, `dev`: своя, если в ней есть
    `looma.yaml`, иначе Looma-версия из `.looma/project`. Второе — переключились ли."""
    root = Path(root).resolve()
    if (root / MANIFEST).is_file():
        return root, False
    inner = project_of(root)
    if (inner / MANIFEST).is_file():
        return inner, True
    return root, False


def _read_origin(source: Path) -> dict:
    try:
        return json.loads((source / WORKSPACE / ORIGIN).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write_origin(source: Path, origin: dict) -> None:
    (source / WORKSPACE / ORIGIN).write_text(
        json.dumps(origin, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


# ------------------------------------------------------- что брать из исходника
def _selection(source: Path, git_dir: Optional[Path]) -> Tuple[List[str], List[str]]:
    """Файлы исходника для копии: (что берём, что пропущено и почему).

    С git — то, что git не игнорирует: `.gitignore` исходника и правила
    копии (`info/exclude`); без git — обход папки по тем же правилам."""
    names: List[str] = []
    skipped: List[str] = []
    if git_dir is not None:
        with tempfile.TemporaryDirectory() as tmp:
            listed = _out("--git-dir", str(git_dir), "--work-tree", str(source), "ls-files",
                          "-o", "--exclude-standard", "-z", cwd=source,
                          env={"GIT_INDEX_FILE": str(Path(tmp) / "index")})
        for name in filter(None, listed.split("\0")):
            if name.endswith("/"):
                skipped.append(f"{name} (вложенный репозиторий git)")
            else:
                names.append(name)
    else:
        rules = list(SKIP) + list(LOCAL)
        for path in sorted(source.rglob("*")):
            relative = PurePosixPath(path.relative_to(source).as_posix())
            if ignored(relative, rules):
                continue
            if path.is_symlink() or path.is_file():
                names.append(relative.as_posix())
    kept = []
    for name in names:
        path = source / name
        try:
            size = path.lstat().st_size
        except OSError:
            continue
        if not path.is_symlink() and size > MAX_FILE:
            skipped.append(f"{name} ({size // 2**20} МБ)")
        else:
            kept.append(name)
    return kept, skipped


def _local_files(source: Path) -> List[str]:
    return sorted(p.name for p in source.iterdir()
                  if p.is_file() and (p.name == ".env" or p.name.startswith(".env.")))


def _copy(source: Path, target: Path, names: List[str]) -> None:
    for name in names:
        destination = target / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source / name, destination, follow_symlinks=False)


def _snapshot(source: Path, repo: Path) -> Tuple[str, List[str]]:
    """Дерево git нынешнего исходника в хранилище копии, без правки рабочих
    файлов копии: (номер дерева, что пропущено)."""
    git_dir = repo / ".git"
    names, skipped = _selection(source, git_dir)
    with tempfile.TemporaryDirectory() as tmp:
        env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        if names:
            _git("--git-dir", str(git_dir), "--work-tree", str(source), "add",
                 "--pathspec-from-file=-", "--pathspec-file-nul", cwd=source, env=env,
                 stdin="\0".join(names))
        tree = _out("--git-dir", str(git_dir), "write-tree", env=env)
    return tree, skipped


def _changes(repo: Path, before: str, after: str) -> List[dict]:
    rows = _out("diff-tree", "-r", "--name-status", "--no-renames", before, after, cwd=repo)
    words = {"A": "добавлен", "M": "изменён", "D": "удалён", "T": "изменён"}
    out = []
    for line in rows.splitlines():
        status, _, name = line.partition("\t")
        out.append({"file": name, "change": words.get(status[:1], status)})
    return out


# ----------------------------------------------------------------- init
def init(source: Path) -> dict:
    """Скопировать проект в `.looma/project`: Looma-версия рядом с исходником."""
    source = Path(source).resolve()
    if not source.is_dir():
        raise PortError(f"нет папки {source}")
    if root_of(source) != source:
        raise PortError(f"{source} сама Looma-версия проекта, исходник лежит в "
                        f"{root_of(source)}")
    workspace = source / WORKSPACE
    target = workspace / PROJECT
    if target.exists():
        raise PortError(f"Looma-версия уже есть: {target}. Что изменилось: `looma port "
                        "status`; новые правки исходника: `looma port sync`")
    workspace.mkdir(exist_ok=True)
    (workspace / ".gitignore").write_text(
        "# Папку ведёт looma-kit (`looma port`): git исходника её не видит.\n*\n",
        encoding="utf-8")
    target.mkdir()
    git = has_git()
    snapshot = ""
    try:
        if git:
            _git("init", "-q", cwd=target)
            (target / ".git" / "info").mkdir(parents=True, exist_ok=True)
            (target / ".git" / "info" / "exclude").write_text(EXCLUDE, encoding="utf-8")
            names, skipped = _selection(source, target / ".git")
        else:
            names, skipped = _selection(source, None)
        _copy(source, target, names)
        local = _local_files(source)
        _copy(source, target, local)
        if git:
            _git("add", "-A", cwd=target)
            _git(*_identity(target), "commit", "-q", "--allow-empty", "-m",
                 "Исходник проекта как был", cwd=target)
            _git("branch", BRANCH, cwd=target)
            snapshot = _out("rev-parse", "HEAD", cwd=target)
    except Exception:
        shutil.rmtree(target, ignore_errors=True)
        raise
    origin = {"source": str(source), "created_at": int(time.time()), "git": git,
              "branch": BRANCH if git else "", "snapshot": snapshot, "files": len(names),
              "skipped": skipped, "local": local, "source_git": _source_git(source)}
    _write_origin(source, origin)
    return {"project": str(target), "source": str(source), "files": len(names),
            "skipped": skipped, "local": local, "git": git, "snapshot": snapshot,
            "report": str(workspace / REPORT)}


def _source_git(source: Path) -> dict:
    """Чем был исходник в своём git (если он там): коммит и были ли правки."""
    if not has_git():
        return {}
    inside = _git("rev-parse", "--is-inside-work-tree", cwd=source, check=False)
    if inside.returncode != 0 or inside.stdout.strip() != "true":
        return {}
    head = _git("rev-parse", "HEAD", cwd=source, check=False).stdout.strip()
    dirty = bool(_git("status", "--porcelain", cwd=source, check=False).stdout.strip())
    return {"commit": head, "dirty": dirty}


# --------------------------------------------------------------- status
def status(path: Path) -> dict:
    """Что поменял перенос и что изменилось в исходнике с тех пор."""
    source = root_of(path)
    target = project_of(source)
    if not target.is_dir():
        return {"exists": False, "source": str(source), "project": str(target)}
    origin = _read_origin(source)
    out = {"exists": True, "source": str(source), "project": str(target),
           "created_at": origin.get("created_at"), "synced_at": origin.get("synced_at"),
           "git": (target / ".git").is_dir()}
    if not out["git"]:
        return out
    out["ported"] = _changes(target, BRANCH, "HEAD")
    out["uncommitted"] = [line[3:] for line in
                          _out("status", "--porcelain", "-uall", cwd=target).splitlines()
                          if line.strip()]
    tree, skipped = _snapshot(source, target)
    out["source_changed"] = _changes(target, f"{BRANCH}^{{tree}}", tree)
    out["skipped"] = skipped
    return out


# ----------------------------------------------------------------- sync
def sync(path: Path) -> dict:
    """Принести новые правки исходника в Looma-версию: снимок исходника
    новым коммитом ветки `original` и её слияние в рабочую ветку копии."""
    source = root_of(path)
    target = project_of(source)
    if not (target / ".git").is_dir():
        raise PortError("Looma-версии с историей нет: заведите её `looma port init`"
                        if not target.is_dir() else
                        "Looma-версия сделана без git: перенести правки исходника можно "
                        "только вручную")
    if _out("status", "--porcelain", cwd=target):
        raise PortError("в Looma-версии есть незакоммиченные правки: закоммитьте их "
                        f"(`git -C {target} commit -am \"…\"`) и повторите")
    before = _out("rev-parse", BRANCH, cwd=target)
    tree, skipped = _snapshot(source, target)
    changed = _changes(target, f"{before}^{{tree}}", tree)
    if not changed:
        return {"changed": [], "merged": False, "conflicts": [], "skipped": skipped,
                "project": str(target)}
    when = time.strftime("%Y-%m-%d %H:%M")
    identity = _identity(target)
    commit = _out(*identity, "commit-tree", tree, "-p", before, "-m",
                  f"Исходник проекта на {when}", cwd=target)
    _git("update-ref", f"refs/heads/{BRANCH}", commit, before, cwd=target)
    merged = _git(*identity, "merge", "--no-edit", "-m", f"Правки исходника на {when}",
                  BRANCH, cwd=target, check=False)
    conflicts = [] if merged.returncode == 0 else \
        _out("diff", "--name-only", "--diff-filter=U", cwd=target).splitlines()
    if merged.returncode != 0 and not conflicts:
        raise PortError(f"слияние не прошло: {(merged.stderr or merged.stdout).strip()}")
    origin = _read_origin(source)
    origin.update(synced_at=int(time.time()), snapshot=commit)
    _write_origin(source, origin)
    return {"changed": changed, "merged": not conflicts, "conflicts": conflicts,
            "skipped": skipped, "project": str(target)}


__all__ = ["BRANCH", "MAX_FILE", "ORIGIN", "PROJECT", "PortError", "REPORT", "WORKSPACE",
           "has_git", "init", "project_of", "resolve", "root_of", "status", "sync"]
