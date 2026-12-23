"""`looma`: сервис от исходников до прода из терминала.

    looma login                    ключ проекта (кабинет автора, раздел «Подключение»)
    looma init hello               заготовка сервиса
    looma dev                      запустить у себя: база и бакет в Docker, модели — dev-токеном
    looma deploy                   собрать релиз и поставить на staging
    looma status                   окружения, адреса, процессы
    looma logs [процесс] -f        лог процесса
    looma promote                  staging → prod
    looma rollback                 prod — на прошлый релиз
    looma secrets set KEY=VALUE    секреты процессов
    looma publish                  карточку и цены — в маркетплейс (через модерацию)
    looma model add …              своя модель в каталоге: веса или адаптер
    looma init demo --template method   сервис с одним методом
    looma engine run [папка]       ранги движка у себя, с каналом вместо агента
    looma engine try [папка]       свой движок на своих узлах, без ревью
    looma engine submit [папка]    версия движка из папки на ревью, для сети
    looma engine submit …          свой движок: версия из репозитория на ревью площадки
    looma comfy inspect <граф>     граф ComfyUI: узлы, наборы узлов, входы, веса, описание вызова
    looma comfy sets               наборы узлов ComfyUI, доступные модели
    looma node connect             подключить свою машину с видеокартой
    looma call <модель> …          пробный вызов модели: чат, изображение, видео, свой API
    looma stats                    запросы, клиенты, события, себестоимость
    looma income                   доход: сервисы, модели, движки, узлы

Сервис (app) берётся из `--app`, иначе по имени из `looma.yaml` текущей папки.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import signal
import socket
import sys
import time
import webbrowser
from pathlib import Path
from typing import List, Optional

from loomafloat import __version__, config, dev, ops, port
from loomafloat.client import Looma, has_job_result
from loomafloat.http import LoomaError
from loomafloat.pack import MANIFEST, PackError, manifest_name

ENVIRONMENTS = ("prod", "staging")


class Stop(Exception):
    """Остановиться с понятной причиной (код 1)."""


def say(text: str = "") -> None:
    print(text, flush=True)


def _looma(args) -> Looma:
    looma = Looma(api_url=getattr(args, "api", None))
    looma.key = config.user_key(looma.base)
    if not looma.key:
        raise Stop("нет ключа: `looma login` (или переменная LOOMA_API_KEY)")
    return looma


def _app_name(args, root: Optional[Path] = None) -> str:
    if getattr(args, "app", None):
        return args.app
    root, _ = port.resolve(root or Path.cwd())
    name = manifest_name(root)
    if name:
        return name
    raise Stop(f"какой сервис? Укажите --app или запустите в папке с {MANIFEST}")


def _when(ts) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else "—"


# ------------------------------------------------------------- вход
def cmd_login(args) -> None:
    looma = Looma(api_url=args.api, key="")
    key = (args.key or "").strip()
    if not key and args.paste:
        say(f"Выпустите ключ в кабинете автора, в разделе «Подключение» ({config.KEYS_PAGE}), "
            "и вставьте его сюда.")
        key = getpass.getpass("ключ: ").strip()
    if not key:
        key = _device_login(looma, open_browser=not args.no_browser)
    looma.key = key
    try:
        me = looma.whoami()
    except LoomaError as exc:
        raise Stop(f"ключ не подошёл: {exc.message}") from None
    path = config.save({"api_url": looma.base, "key": key})
    who = me.get("email") or ("администратор" if me.get("role") == "admin" else "ключ принят")
    say(f"Готово: {who}, проект {me.get('project_id') or '—'}. Настройки: {path}")


def _device_login(looma: Looma, *, open_browser: bool = True) -> str:
    """Вход через браузер: код здесь, подтверждение в кабинете автора, ключ — сюда."""
    from loomafloat.http import send_json

    codes = send_json("POST", looma.url("/api/device/code"),
                      {"client": f"looma {__version__}", "hostname": socket.gethostname()})
    page = codes.get("verification_uri_complete") or codes["verification_uri"]
    say(f"Откройте {page}")
    say(f"и подтвердите вход. Код: {codes['user_code']}")
    if open_browser:
        try:
            webbrowser.open(page)
        except Exception:
            pass
    deadline = time.monotonic() + float(codes.get("expires_in") or 600)
    interval = max(1.0, float(codes.get("interval") or 3))
    while time.monotonic() < deadline:
        time.sleep(interval)
        try:
            answer = send_json("POST", looma.url("/api/device/token"),
                               {"device_code": codes["device_code"]})
        except LoomaError as exc:
            if exc.kind == "authorization_pending":
                continue
            # Сеть моргнула или сервер перезапускается — код ещё жив, ждём дальше.
            if exc.status == 0 or exc.status == 429 or exc.status >= 500:
                continue
            raise Stop(exc.message) from None
        return answer["key"]
    raise Stop("код истёк: запустите `looma login` ещё раз")


def cmd_logout(args) -> None:
    say("Ключ забыт." if config.forget() else "Ключ и так не сохранён.")


def cmd_whoami(args) -> None:
    me = _looma(args).whoami()
    say(f"{me.get('email') or me.get('role') or 'ключ'} · проект {me.get('project_id') or '—'} · "
        f"права: {', '.join(me.get('scopes') or []) or '—'} · {config.api_url(args.api)}")


# --------------------------------------------------------- заготовка
def cmd_init(args) -> None:
    target = Path(args.dir or args.name or args.template)
    try:
        made = ops.init(target, args.template, args.name)
    except ops.OpError as exc:
        raise Stop(str(exc)) from None
    say(f"Заготовка «{args.template}» лежит в {made['directory']}. Дальше:")
    say(f"  cd {os.path.relpath(made['directory'])}")
    if args.template == "method":
        say("  # Укажите свою модель и путь в looma.yaml")
    else:
        say("  looma dev       # у себя, с окружением платформы")
    say("  looma deploy    # релиз на staging")


def cmd_sdk(args) -> None:
    root = Path(args.dir)
    if not (root / MANIFEST).exists():
        raise Stop(f"в {root.resolve()} нет {MANIFEST}")
    files = ops.vendor(root)
    say(f"SDK loomafloat {__version__} лежит в {(root / 'loomafloat').resolve()} ({len(files)} файла)")


# ------------------------------------------------- оценка, проверка, skills
def cmd_assess(args) -> None:
    try:
        report = ops.assess(Path(args.dir))
    except ops.OpError as exc:
        raise Stop(str(exc)) from None
    text = report.pop("markdown")
    if args.json:
        say(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        sys.stdout.write(text)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"отчёт записан в {args.out}", file=sys.stderr if args.json else sys.stdout)


def _here(root: Path) -> Path:
    """Папка сервиса: своя или Looma-версия проекта из `.looma/project`."""
    found, switched = port.resolve(root)
    if switched:
        say(f"Looma-версия проекта: {os.path.relpath(found)}")
    return found


# ------------------------------------------------------- Looma-версия проекта
def cmd_port(args) -> None:
    try:
        if args.action == "init":
            done = port.init(Path(args.dir))
        elif args.action == "sync":
            done = port.sync(Path(args.dir))
        else:
            done = port.status(Path(args.dir))
    except ops.OpError as exc:
        raise Stop(str(exc)) from None
    if args.json:
        say(json.dumps(done, ensure_ascii=False, indent=2))
        return
    for line in ops.port_lines(args.action, done):
        say(line)


def cmd_validate(args) -> None:
    looma = Looma(api_url=getattr(args, "api", None))
    looma.key = config.user_key(looma.base)
    try:
        result = ops.validate(looma if looma.key else None, _here(Path(args.dir)))
    except (ops.OpError, PackError) as exc:
        raise Stop(str(exc)) from None
    for problem in result["problems"]:
        say(f"ошибка: {problem}")
    for warning in result["warnings"]:
        say(f"внимание: {warning}")
    for model in result["models"]:
        state = {"ready": "отвечает", "cold": "спит", "missing": "нет в каталоге",
                 "unknown": "не проверена"}.get(model.get("status"), model.get("status"))
        say(f"модель {model['model']} (gpu.{model['step']}): {state}")
    if result["archive"]:
        say(f"архив: {result['archive']['files']} файлов, "
            f"{result['archive']['bytes'] / 1024:.0f} КБ")
    if not result["ok"]:
        raise Stop("манифест не годится: поправьте ошибки выше")
    say("манифест годится" + (": есть предупреждения" if result["warnings"] else ""))


def cmd_check(args) -> None:
    looma = _looma(args)
    app = _app_name(args)
    if args.public:
        result = ops.check(ops.app_url(looma, app, args.env), path=args.path)
    else:
        result = ops.check_app(looma, app, args.env, args.path)
    say(f"{result['url']}: " + (f"{result['status']} за {result['seconds']} с" if result["status"]
                                else f"нет ответа ({result.get('error')})"))
    if result.get("body"):
        say(result["body"][:600])
    if not result["ok"]:
        raise Stop("сервис не ответил как надо: `looma logs --env "
                   f"{args.env}` покажет почему")


def cmd_models(args) -> None:
    looma = _looma(args)
    query = getattr(args, "query", "") or ""
    rows = looma.models(query)
    if not rows:
        if query:
            say(f"модели {query} в каталоге нет. Веса с HuggingFace заводятся моделью один раз "
                f"под адресом репозитория: `looma model add --repo {query}`")
        else:
            say("моделей нет")
        return
    width = max(len(m["id"]) for m in rows)
    for m in sorted(rows, key=lambda m: (m.get("kind") or "", m["id"])):
        state = {"cold": "спит", "ready": "отвечает"}.get(m.get("status"), m.get("status") or "")
        if m.get("contract"):
            state = (m.get("mode") or "sync") + " · " + json.dumps(m["contract"], ensure_ascii=False)
        context = f" · контекст {m['context']}" if m.get("context") else ""
        vector = f" · вектор {m['dimensions']}" if m.get("dimensions") else ""
        # Доступные сборки модели.
        builds = m.get("builds") or []
        built = f" · сборки {', '.join(builds)}" if len(builds) > 1 else ""
        # Модель на движке автора говорит на нескольких языках: все они видны.
        spoken = f" · языки {ops.kinds_text(m['kinds'])}" if len(m.get("kinds") or []) > 1 else ""
        say(f"{m['id']:<{width}}  {m.get('kind') or 'text':<9} {state}{context}{vector}"
            + spoken + built + ops.model_price_text(m))
    say("в манифесте модель указывают по имени: gpu: { шаг: { model: <имя> } }")


def _model_lines(entry: dict, environment: Optional[dict] = None) -> list:
    """Своя модель подробно — строками для человека. `environment`: окружение
    версии движка автора (`ops.engine_environment`)."""
    row = ops.entry_row(entry)
    lines = [f"{row['name']}: {row['form']}, {row['kind']}, "
             f"{ops.ENTRY_STATES.get(row['status'], row['status'])}, {row['publication']}"]
    if row.get("summary"):
        lines.append(f"  описание: {row['summary']}")
    if row.get("engine"):
        lines.append(f"  движок: {row['engine']}, версия {row.get('engine_version')}")
    if ops.environment_text(environment):
        lines.append(f"  окружение движка: {ops.environment_text(environment)}")
    if ops.topology_text(entry.get("topology")):
        lines.append(f"  топология движка: {ops.topology_text(entry['topology'])}; реплика "
                     "встаёт и перезапускается целиком, вызовы принимает ранг 0")
    newer = (entry.get("engine_update") or {}).get("version")
    if newer:
        lines.append(f"  вышла версия {newer} движка: `looma model set {row['name']} "
                     f"--engine-version {newer}`")
    if any(r.get("outdated") for r in entry.get("replicas") or []):
        lines.append("  реплики переходят на новую версию: прежняя отвечает, пока новая "
                     "не поднимется")
    if row.get("repo"):
        lines.append(f"  веса: {row['repo']}")
    costly = [b.get("label") if b.get("personal") else b.get("build")
              for b in entry.get("builds") or [] if b.get("costly")]
    if costly:
        lines.append(f"  сборки дороже цены модели: {', '.join(costly)}; разницу с каждого "
                     "вызова на них платите вы (поднимите цену или отцепите: "
                     "`looma build detach`)")
    fresh = (entry.get("weights_update") or {}).get("version")
    if fresh:
        lines.append(f"  вышла версия {fresh} весов: `looma model set {row['name']} "
                     "--weights-version latest`")
    if (entry.get("launch_spec") or {}).get("adapter"):
        lines.append(f"  адаптер: {entry['launch_spec']['adapter']}")
    replicas = row["replicas"]
    lines.append(f"  реплики: работает {replicas['running']}, держать всегда "
                 f"{replicas['min']}")
    if (entry.get("launch_spec") or {}).get("own_node"):
        lines.append(f"  узел: только {entry['launch_spec']['own_node']}")
    elif row.get("own_nodes"):
        lines.append("  узлы: только свои")
    lines.append(f"  цена: {ops.entry_price(entry)}")
    if row.get("note"):
        lines.append(f"  внимание: {row['note']}")
    if row.get("review_note"):
        lines.append(f"  отклонена: {row['review_note']}")
    return lines


def _entry_environment(looma, entry: dict) -> Optional[dict]:
    """Окружение версии движка автора, на которой стоит модель."""
    row = ops.entry_row(entry)
    if not row.get("engine"):
        return None
    return ops.engine_environment(looma, row["engine"], row.get("engine_version"))


def cmd_comfy(args) -> None:
    looma = _looma(args)
    if args.action == "sets":
        try:
            found = looma.comfy.extensions()
        except LoomaError as exc:
            raise Stop(str(exc)) from None
        if args.json:
            say(json.dumps(found, ensure_ascii=False, indent=2))
            return
        if not found:
            say("наборов узлов пока нет: граф собирается из узлов ядра. Свой набор подают "
                "расширением движка comfyui: `looma engine submit <папка> --extension`")
            return
        for item in found:
            for line in ops.comfy_set_lines(item):
                say(line)
        return
    if args.action == "runs":
        return _comfy_runs(looma, args)
    if args.action == "editor":
        try:
            made = looma.comfy.editor()
        except LoomaError as exc:
            raise Stop(str(exc)) from None
        opened = False
        if not args.no_wait:
            import webbrowser

            try:
                opened = webbrowser.open(made["url"])
            except Exception:                        # noqa: BLE001 — браузера может не быть
                opened = False
        say(("редактор ComfyUI открыт в браузере" if opened else "откройте в браузере:")
            + f"\n{made['url']}")
        say("вход учётной записью витрины Looma Float; в первый раз редактор попросит "
            "разрешить ему доступ к вашему каталогу (отозвать: витрина, «Доступы сервисов»)")
        say("Новая вкладка сохраняет граф как приватный метод сервиса. "
            "«Запустить» создаёт пробу, история доступна в `looma comfy runs`. "
            "Для внешнего доступа сохраните граф и выберите «Опубликовать» в меню Looma Float. "
            "Вызов откроется после публикации карточки. Исходный граф останется закрытым.")
        return
    if not args.graph:
        raise Stop("нужен файл графа в API-формате или номер задания cmp_…")
    if args.write and Path(args.write).exists():
        raise Stop(f"{args.write} уже есть: черновик не перезаписывает файл")
    try:
        graph, source = ops.graph_source(looma, args.graph, args.write or "")
        report = looma.comfy.inspect(graph)
    except (ops.OpError, LoomaError) as exc:
        raise Stop(str(exc)) from None
    if args.json:
        say(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        for line in ops.inspect_lines(report):
            say(line)
    if args.write:
        target = Path(args.write)
        graph_file = os.path.relpath(source.resolve(), target.resolve().parent)
        target.write_text(ops.comfy_yaml(report, graph_file), encoding="utf-8")
        blank = [w["file"] for w in (report.get("draft") or {}).get("weights") or []
                 if not w.get("repo")]
        todo = f"Допишите repo у {', '.join(blank)}, проверьте" if blank else "Проверьте"
        say(f"Черновик описания: {target}. {todo} входы и выход. Для сохранения откройте `looma comfy editor`.")


def cmd_access(args) -> None:
    """Доступы сервисов к своему каталогу: список и отзыв."""
    looma = _looma(args)
    try:
        if args.action == "list":
            rows = looma.access.list()
            if args.json:
                return say(json.dumps(rows, ensure_ascii=False, indent=2))
            for line in ops.access_lines(rows):
                say(line)
            return
        if not args.id or not str(args.id).isdigit():
            raise Stop("какой доступ отозвать? looma access revoke <номер>, номер из `looma access`")
        looma.access.revoke(int(args.id))
        say(f"доступ {args.id} отозван: сервис перестанет действовать в вашем каталоге со "
            "следующего запроса; записи, которые он завёл, остаются у вас")
    except LoomaError as exc:
        raise Stop(str(exc)) from None


def cmd_weights(args) -> None:
    """Записи весов: список, add, show, open, close, rm."""
    looma = _looma(args)
    action, ref = args.action, args.ref
    try:
        if action == "list":
            doc = looma.weights.view()
            if args.json:
                return say(json.dumps(doc, ensure_ascii=False, indent=2))
            for line in ops.weight_records_lines(doc):
                say(line)
            return
        if not ref:
            raise Stop(f"что {'добавить' if action == 'add' else 'взять'}? looma weights {action} "
                       + ("владелец/репозиторий или владелец/репозиторий/путь/файл.safetensors"
                          if action == "add" else "автор/веса"))
        if action == "add":
            made = looma.weights.add(ref.replace("https://huggingface.co/", ""),
                                     name=args.name or "", summary=args.summary or "",
                                     revision=args.revision or "", folder=args.folder or "",
                                     public=args.open)
            if args.json:
                return say(json.dumps(made, ensure_ascii=False, indent=2))
            verb = (f"версия {made['version']}" if made.get("new_version")
                    else f"коммит тот же, версия {made['version']}")
            if made.get("address"):
                # Одни веса — одна запись по адресу репозитория (шаг 4).
                whose = "ваша" if made.get("mine") else "площадки, общая"
                say(f"{made['ref']}: " + ("уже есть, " if made.get("existed") else "")
                    + f"{ops.weights_size(made.get('bytes'))}, коммит {made['revision'][:8]}, "
                    f"{verb}; запись {whose}")
            else:
                say(f"{made['ref']}: {ops.weight_content(made)}, "
                    f"{ops.weights_size(made.get('bytes'))}, коммит {made['revision'][:8]}, {verb}; "
                    + ("открыта авторам" if made.get("visibility") == "public"
                       else "видите только вы"))
            if made.get("note"):
                say(made["note"])
            if made.get("model"):
                say(f"модель на этих весах уже есть: {made['model']}, зовите её; на новый коммит "
                    "её переводит владелец модели (у модели площадки администратор): `looma "
                    f"model set {made['model']} --weights-version latest`"
                    if made.get("new_version") else
                    f"модель на этих весах уже есть: {made['model']}, зовите её")
            elif made.get("whole"):
                say(f"модель: `looma model add --weights {made['ref']}` (имя модели будет адресом "
                    "весов)")
            return
        full = ops.weight_ref(looma, ref)
        if action == "show":
            doc = looma.weights.get(full)
            if args.json:
                return say(json.dumps(doc, ensure_ascii=False, indent=2))
            say(f"{doc['ref']}: {ops.weight_content(doc)}"
                + (f" ({doc['summary']})" if doc.get("summary") else ""))
            say(f"  {ops.WEIGHT_VISIBILITY.get(doc.get('visibility'), doc.get('visibility'))}"
                + (f"; закрыта площадкой: {doc['closed']}" if doc.get("closed") else "")
                + f"; моделей на ней {doc.get('used_by') or 0}"
                + (f": {', '.join(doc['models'])}" if doc.get("models") else ""))
            for version in doc.get("versions") or []:
                say(f"  версия {version['number']}: коммит {version['revision'][:12]}, "
                    f"{ops.weights_size(version.get('bytes'))}"
                    + ("" if version.get("status") == "approved" else f", {version.get('status')}"))
            for item in doc.get("files") or []:
                if not doc.get("whole"):
                    say(f"  файл {item['path']} {ops.weights_size(item.get('size'))}"
                        + (f", папка {item['folder']}" if item.get("folder") else ""))
            return
        if action in ("open", "close"):
            doc = looma.weights.update(full, {"open": action == "open"})
            say(f"{doc['ref']}: " + ("открыта, другие авторы могут собрать на ней модель"
                                     if doc.get("visibility") == "public"
                                     else "видите только вы; чужие модели на ней работают дальше"))
            return
        if action == "rm":
            gone = looma.weights.remove(full)
            say(f"{gone['ref']} убрана" + (f"; модели на ней ({gone['used_by']}) работают дальше: "
                                          "репозиторий и коммит закреплены в них самих"
                                          if gone.get("used_by") else ""))
            return
    except (LoomaError, ops.OpError) as exc:
        raise Stop(str(exc)) from None


def _comfy_runs(looma, args) -> None:
    """Свои вызовы черновиков графов ComfyUI: задания `/v1/jobs` вида
    run на движке ComfyUI, свежие первыми. Один подробно и снятие:
    `looma job`."""
    if args.graph:
        raise Stop(f"один вызов подробно: `looma job {args.graph}`; снять: `looma job "
                   f"{args.graph} --cancel`")
    try:
        found = looma.jobs("run", limit=50, engine=ops.COMFY_ENGINE)
    except LoomaError as exc:
        raise Stop(str(exc)) from None
    if args.json:
        return say(json.dumps(found, ensure_ascii=False, indent=2))
    if not found:
        return say("Вызовов графов нет. Откройте редактор командой looma comfy editor.")
    for doc in found:
        say(f"{doc['id']}  {ops.compute_state(doc)}")


def cmd_engine(args) -> None:
    action, name = args.action, args.name
    if action is None:
        # Прежний список своих движков убран в 0.10.0 (решение 06.12.2026): свой
        # код и сборки одним списком в `looma build list`.
        print(args.usage(), end="")
        say("свои движки и расширения с ревью и ходом сборки образа: `looma build list`")
        return
    if action == "run":
        _engine_run(args)
        return
    looma = _looma(args)
    try:
        if action == "try":
            root = Path(name or ".")
            if not looma.engines.mine().get("handle"):
                raise Stop("сначала задайте имя автора, с него начинаются имена движков: "
                           "`looma model name <имя>`")
            data, kind, files, notes = _engine_archive(args, root, own=True)
            made = looma.engines.try_archive(data, kind=kind)
            for line in ops.layer_lines(made) + notes:
                say(line)
            version = made.get("submitted")
            shape = next((v.get("topology") for v in made.get("versions") or []
                          if v.get("number") == version), None)
            if kind == "engine" and ops.topology_text(shape):
                # Реплика из нескольких рангов: на свои узлы она встаёт с --own,
                # ранги раскладываются по всем своим узлам сразу.
                say(f"версия {version} без ревью: работает только на ваших узлах. Ранги "
                    "встанут на ваши узлы: на один, если хватает карт, или на несколько. "
                    f"Проверить без запуска: `looma model check --engine {made['ref']} --own`; "
                    f"модель на ней: `looma model add <имя> --engine {made['ref']} --own`. "
                    "Уже есть модель: `looma model set <имя> --engine-version "
                    f"{version}`. У себя без узлов: `looma engine run {root}`")
                return
            say(f"версия {version} без ревью: работает только на ваших узлах. "
                + ("Модель на ней: `looma model add <имя> --engine "
                   f"{made['ref']}` (встанет на свой узел; узлы: `looma node list`). "
                   "Уже есть модель: `looma model set <имя> --engine-version "
                   f"{version}`" if kind == "engine" else _how_to_use(made)))
            if kind == "engine":
                # Языки движка: модель на нём отвечает на адресах площадки (Д7).
                from loomafloat import ranks

                handle = looma.engines.mine().get("handle") or "автор"
                say(ops.language_calls(ranks.read_manifest(root).get("kinds") or [],
                                       f"{handle}/<имя>"))
        elif action == "submit":
            github = bool(args.repo or args.commit)
            if github and (not args.repo or not args.commit):
                raise Stop("из GitHub нужны оба: --repo https://github.com/вы/репозиторий "
                           "--commit <коммит целиком> [--path папка]. Или подайте папку: "
                           "`looma engine submit <папка>`")
            if github and name:
                raise Stop("либо папка, либо --repo и --commit: вместе не нужно")
            if not looma.engines.mine().get("handle"):
                raise Stop("сначала задайте имя автора, с него начинаются имена движков: "
                           "`looma model name <имя>`")
            notes: list = []
            if github:
                if args.image_repo:
                    raise Stop("--image-repo собирает образ из папки: подайте папку, "
                               "`looma engine submit <папка> --image-repo …`; из GitHub "
                               "образ берётся по готовому ref")
                made = looma.engines.submit(repo=args.repo, commit=args.commit,
                                            path=args.path or "",
                                            kind="extension" if args.extension else "engine",
                                            fee=ops.fee_of(args.fee), own=args.own)
            else:
                data, kind, files, notes = _engine_archive(args, Path(name or "."),
                                                           own=args.own)
                if args.own:
                    made = looma.engines.try_archive(data, kind=kind)
                else:
                    made = looma.engines.submit_archive(data, kind=kind,
                                                        fee=ops.fee_of(args.fee),
                                                        origin=args.origin or "")
            for line in ops.layer_lines(made) + notes:
                say(line)
            if args.own:
                say(f"версия {made.get('submitted')} без ревью: работает только на ваших "
                    f"узлах. Её {_how_to_use(made)}")
                return
            image = any(v.get("form") == "image" and v["number"] == made.get("submitted")
                        for v in made.get("versions") or [])
            say((f"версия {made.get('submitted')}: площадка собирает образ, это несколько минут; "
                 "ход виден в `looma build list`. Собранную версию" if image else
                 f"версия {made.get('submitted')} ждёт проверки площадки. Одобренную версию")
                + f" {_how_to_use(made)}")
        elif action == "code":
            if not name or "/" not in name:
                raise Stop("чей движок? looma engine code автор/движок [--file путь] "
                           "[--number версия]")
            if args.file:
                doc = looma.engines.code_file(name, args.file, number=args.number)
                print("(файл не текстовый)" if doc.get("binary") else doc.get("text", ""),
                      end="" if str(doc.get("text", "")).endswith("\n") else "\n")
                return
            for line in ops.code_lines(looma.engines.code(name, number=args.number)):
                say(line)
        elif action in ("show", "open", "close"):
            if not name:
                raise Stop(f"какой движок? looma engine {action} <имя>")
            layer = ops.find_layer(looma, name)
            if action != "show":
                layer = looma.engines.share(layer["ref"], action == "open")
                say("открыт: другие авторы собирают на нём свои модели" if action == "open"
                    else "закрыт: виден только вам")
            for line in ops.layer_lines(layer):
                say(line)
    except ops.OpError as exc:
        raise Stop(str(exc)) from None
    except LoomaError as exc:
        raise Stop(str(exc)) from None


def _engine_archive(args, root: Path, *, own: bool) -> tuple:
    """Архив папки движка для подачи; образ по Dockerfile kit собирает и
    отправляет в реестр автора (`ops.engine_archive`). Ответ: (архив, вид,
    файлы, заметки после подачи)."""
    try:
        found = ops.engine_archive(root, own=own, image_repo=args.image_repo or "",
                                   arch=args.arch, say=say)
    except PackError as exc:
        raise Stop(str(exc)) from None
    say(f"папка {root.resolve().name}: {len(found['files'])} файлов, "
        f"{len(found['data']) // 1024} КБ в архиве")
    return found["data"], found["kind"], found["files"], found["notes"]


def _engine_run(args) -> None:
    """Ранги движка у себя: процессы по договору и канал между ними вместо
    агента (`loomafloat/ranks.py`). Без площадки и входа."""
    from loomafloat import ranks

    options = {}
    for pair in args.option or []:
        key, sep, value = pair.partition("=")
        if not sep or not key:
            raise Stop(f"--option {pair}: нужно поле=значение")
        try:
            options[key] = json.loads(value)
        except ValueError:
            options[key] = value
    try:
        code = ranks.run(Path(args.name or "."), ranks=args.ranks, port=args.port,
                         python=args.python, model=args.weights or "", options=options,
                         say=say, build=args.build)
    except ranks.RanksError as exc:
        raise Stop(str(exc)) from None
    if code:
        sys.exit(code)


def cmd_hf(args) -> None:
    """Аккаунты HuggingFace автора: модели на их весах — его модели."""
    looma = _looma(args)
    try:
        if args.action == "forget":
            if not args.name:
                raise Stop("какой аккаунт? looma hf forget <аккаунт>")
            looma.hf_forget(args.name)
            say(f"{args.name}: подтверждение снято; модели на его весах снова модели площадки")
            return
        doc = looma.hf_accounts()
        if args.action == "login":
            if not doc.get("enabled"):
                raise Stop("вход через HuggingFace на площадке ещё не настроен")
            url = doc.get("login_url") or ""
            opened = False
            try:
                import webbrowser

                opened = webbrowser.open(url)
            except Exception:                       # noqa: BLE001 — браузера может не быть
                opened = False
            say(("открыт браузер: " if opened else "откройте в браузере: ") + url)
            say("нужен вход в кабинет автора; HuggingFace покажет ваш аккаунт и организации, где "
                "вы администратор. После входа: `looma hf`")
            return
        rows = doc.get("accounts") or []
        if not rows:
            say("подтверждённых аккаунтов HuggingFace нет. Если веса на HuggingFace ваши: "
                "`looma hf login`, и модели на них станут вашими (цена, доход)")
            return
        for row in rows:
            say(f"{row['name']}: {'организация' if row.get('kind') == 'org' else 'аккаунт'}, "
                "модели на его весах ваши")
    except LoomaError as exc:
        raise Stop(str(exc)) from None


def cmd_build(args) -> None:
    """Сборки: list, show, add, set, attach, detach."""
    looma = _looma(args)
    action, ref = args.action, args.ref
    try:
        if action == "list":
            if ref:
                found = looma.models(ref)
                if not found:
                    raise Stop(f"модели {ref} в каталоге нет: `looma models {ref}`")
                model = found[0]
                builds = model.get("builds") or []
                if args.json:
                    result = {"model": model["id"], "builds": builds}
                    if "automatic_builds" in model:
                        result["automatic_builds"] = model["automatic_builds"]
                    return say(json.dumps(result, ensure_ascii=False, indent=2))
                say(f"{model['id']}: сборки {', '.join(builds) or 'не указаны'}")
                if "automatic_builds" in model:
                    say("Для автоматического выбора доступны " + ", ".join(model["automatic_builds"]))
                say("Закрепить сборку можно через "
                    f"`looma call {model['id']} --build <сборка>` или build: в шаге gpu:")
                return
            rows = looma.builds.list()
            if args.json:
                # Форма ответа прежняя: список сборок.
                return say(json.dumps(rows, ensure_ascii=False, indent=2))
            for row in rows:
                say(ops.build_line(row))
            # Весь свой код: движки и расширения с версиями, ревью, ходом сборки
            # образа и начислениями (один список вместо прежних двух).
            code = looma.engines.mine().get("layers") or []
            if code:
                say("свой код (движки и расширения):")
                for layer in code:
                    for line in ops.layer_lines(layer):
                        say("  " + line)
            say("подробно: `looma build show <сборка>`; свою из движка и расширений: "
                "`looma build add <имя> --engine <движок> --ext <автор/набор>`; свой код: "
                "`looma engine submit <папка>`")
            return
        if not ref:
            raise Stop(f"какая сборка? looma build {action} "
                       + {"add": "<имя> --engine <движок> --ext <автор/набор>",
                          "attach": "<модель> <сборка>",
                          "detach": "<модель> <сборка>"}.get(action, "<автор/сборка>"))
        if action == "show":
            row = looma.builds.get(ref)
            if args.json:
                return say(json.dumps(row, ensure_ascii=False, indent=2))
            for line in ops.build_lines(row):
                say(line)
            return
        if action == "add":
            if not args.engine or not args.ext:
                raise Stop("сборка это движок и расширения: --engine <движок> --ext "
                           "<автор/набор> (можно несколько раз). Движок без расширений уже "
                           "сборка, заводить её не нужно")
            made = looma.builds.add(ref, engine=args.engine, extensions=args.ext,
                                    summary=args.summary or "", cards=args.cards or "",
                                    surcharge=({} if args.free else ops.price_of(args.surcharge))
                                    if (args.surcharge or args.free) else None)
            for line in ops.build_lines(made):
                say(line)
            say(f"к модели: `looma build attach <модель> {made['ref']}`")
            return
        if action == "set":
            if not (args.summary is not None or args.cards is not None or args.surcharge
                    or args.free):
                raise Stop("что поменять? --summary, --cards, --surcharge единица=рубли или "
                           "--free")
            made = looma.builds.update(
                ref, summary=args.summary, cards=args.cards,
                surcharge=({} if args.free else ops.price_of(args.surcharge))
                if (args.surcharge or args.free) else None)
            for line in ops.build_lines(made):
                say(line)
            return
        if action == "attach":
            if not args.build:
                raise Stop("какую сборку? looma build attach <модель> <сборка>")
            made = looma.builds.attach(ref, args.build, own=args.own, name=args.name or "")
            if args.own and made.get("already"):
                say(f"Личная сборка уже присоединена. Для вызова используйте {made['label']}.")
            elif args.own:
                say(f"{made['label']}: ваша сборка модели на ваших узлах, отвечает только вам и "
                    f"вашим сервисам; зовут по имени {made['label']}")
            else:
                for line in ops.attached_lines(made, ref, args.build):
                    say(line)
            return
        if action == "detach":
            if not args.build:
                raise Stop("какую сборку? looma build detach <модель> <сборка>")
            row = _build_row(looma, ref, args.build)
            # Сборку, присоединённую к модели площадки, присоединивший в своих
            # моделях не видит: отцепляет по имени модели и сборки.
            looma.builds.detach(row) if row is not None else \
                looma.builds.detach(model=ref, build=args.build)
            say(f"сборка {args.build} отцеплена от модели {ref}; её реплики снимаются")
            return
        raise Stop(f"неизвестное действие {action}")
    except (LoomaError, ops.OpError) as exc:
        raise Stop(str(exc)) from None


def _build_row(looma, model: str, build: str) -> Optional[int]:
    """Номер строки сборки модели: из своих моделей (сборка своей модели или
    своя сборка на своих узлах); нет среди своих — None, сервер найдёт её по
    имени модели и сборки."""
    for entry in looma.entries.list():
        names = {entry.get("label"), entry.get("name")}
        for row in entry.get("builds") or []:
            if (model in names and row.get("build") == build) or row.get("label") == build:
                return int(row["id"])
        if entry.get("label") == build and entry.get("model_of"):
            return int(entry["id"])
    return None


GRAPH_HELP = "Откройте `looma comfy editor`, чтобы сохранить граф как метод сервиса."


def cmd_model(args) -> None:
    looma = _looma(args)
    action, name = args.action, args.name
    try:
        if action == "list":
            doc = looma.entries.mine()
            if not doc["services"]:
                say("своих моделей нет: `looma model add --repo владелец/модель` (модель "
                    "зовётся адресом весов)")
                return
            width = max(len(e["label"]) for e in doc["services"])
            for entry in doc["services"]:
                row = ops.entry_row(entry)
                say(f"{row['name']:<{width}}  {row['form']:<9} {row['kind']:<9} "
                    f"{ops.ENTRY_STATES.get(row['status'], row['status']):<11} "
                    f"{row['publication']:<16} {ops.entry_price(entry)}")
        elif action == "name":
            known = looma.entries.mine().get("handle") or ""
            if not name:
                say(f"имя автора: {known}" if known else
                    "имя автора не задано: `looma model name <имя>`. С него начинаются имена "
                    "движков, сборок и своих весов (`автор/имя`), задаётся один раз")
            elif known:
                raise Stop(f"имя автора уже задано: {known}. Оно не меняется")
            else:
                looma.entries.set_handle(name)
                say(f"имя автора: {name}. Движки, сборки и свои веса будут зваться {name}/<имя>; "
                    "модель на весах HuggingFace зовётся адресом весов")
        elif action == "adapters":
            rows = looma.entries.adapters()
            if not rows:
                say("адаптеров нет: адаптер появляется после обучения или загружается файлами")
            for a in rows:
                say(f"{a['name']:<24} обучен на {a['base_model']}")
        elif action == "check" and args.from_:
            found = looma.entries.check({**ops.options_of(args.set), **ops.read_comfy(args.from_)})
            model = found.get("model") or {}
            say(f"граф проходит: ComfyUI {model.get('comfyui')}, род {model.get('kind')} "
                f"({ops.COMFY_KINDS.get(model.get('kind'), '')}), весов "
                f"{model.get('weights_gib', 0)} ГиБ, на карту {model.get('vram_gib')} ГиБ")
            for note in model.get("notes") or []:
                say(f"  {note}")
            if found.get("fits"):
                say("в сети есть карта с такой памятью: граф считается на реплике ComfyUI")
            else:
                say(f"сейчас карты под граф нет: {found.get('error')}")
            say(GRAPH_HELP)
        elif action == "check":
            if not args.repo and not args.weights and "/" not in (args.engine or ""):
                raise Stop("что проверить? looma model check --weights автор/веса, --repo "
                           "владелец/модель или --from описание.comfy.yaml")
            found = looma.entries.check({**({"repo": args.repo} if args.repo else {}),
                                         **({"weights": ops.weight_ref(looma, args.weights)}
                                            if args.weights else {}),
                                         **({"engine": args.engine} if args.engine else {}),
                                         **({"contours": ["own"]} if args.own else {}),
                                         **({"own_node": args.node} if args.node else {}),
                                         **ops.options_of(args.set)})
            weights = found.get("weights")
            if weights:
                say(f"веса проходят: safetensors, "
                    f"{weights.get('weights_bytes', 0) / 2**30:.1f} ГиБ, своего кода модели нет")
            environment = ops.engine_environment(looma, found.get("engine") or args.engine or "")
            if ops.environment_text(environment):
                say(f"движок {found.get('engine') or args.engine}: окружение "
                    f"{ops.environment_text(environment)}")
            needs = ops.NODE_NEEDS.get((environment or {}).get("kind") or "")
            where = ("на вашем узле " + args.node if args.node else
                     "на ваших узлах" if args.own else "в сети")
            if found.get("topology") and ops.topology_text(found["topology"]):
                say(f"движок {found.get('engine')}: {ops.topology_text(found['topology'])}; "
                    "вызовы принимает ранг 0")
                if found.get("fits"):
                    say(f"модель встанет {where}: реплика из рангов ({found.get('stages')})")
                else:
                    say(f"сейчас ранги {where} не встают")
                for line in ops.ranks_lines(found.get("ranks")):
                    say(line)
            elif found.get("fits"):
                stages = found.get("stages") or 1
                say(f"модель встанет {where}: " + (f"по частям на {stages} узлах" if stages > 1
                                                   else "целиком на одном узле"))
            else:
                say(f"сейчас модель поставить некуда: {found.get('error')}")
            if not found.get("fits") and needs:
                say(f"окружению движка нужен {needs}; почему не годится каждый свой узел: "
                    "`looma node list`")
            for note in found.get("notes") or []:
                say(note)
        elif action == "add":
            if args.from_:
                raise Stop(GRAPH_HELP)
            payload = ops.entry_payload(
                name=name or "", repo=args.repo or "", engine=args.engine or "",
                launch_spec=ops.options_of(args.set), base=args.base or "", adapter=args.adapter or "",
                summary=args.summary or "", always=args.always, own=args.own,
                node=args.node or "",
                weights=ops.weight_ref(looma, args.weights) if args.weights else "")
            made = ops.add_entry(looma, payload)
            if made.get("owner") == "platform":
                # Чужие открытые веса: модель площадки под адресом весов (шаг 4).
                say(f"{made['name']}: модель площадки на открытых весах; её видят и зовут "
                    "все, цену ставит площадка, она спит без вызовов")
                if made.get("note"):
                    say(made["note"])
                say(f"вызвать: gpu: {{ шаг: {{ model: {made['name']} }} }}. Если репозиторий "
                    "ваш, подтвердите это входом через HuggingFace (`looma hf login`): "
                    "модель станет вашей, с вашей ценой")
                return
            for line in _model_lines(made, _entry_environment(looma, made)):
                say(line)
            if made.get("note"):
                say(made["note"])
            say(f"вызвать: gpu: {{ шаг: {{ model: {made['label']} }} }}; сейчас модель видите "
                f"только вы, для всех: `looma model publish {made['label']}`")
        elif action in ("show", "set", "logs", "publish", "unpublish", "delete"):
            if not name:
                raise Stop(f"какая модель? looma model {action} <имя>")
            if action == "set" and args.from_:
                raise Stop(GRAPH_HELP)
            entry = ops.find_entry(looma, name)
            if action == "logs":
                doc = looma.entries.logs(entry["id"], tail=args.tail)
                if not doc["replicas"]:
                    say("реплик пока не было: модель поднимется на первый вызов или с --always")
                for row in doc["replicas"]:
                    where = f" на {row['node']}" if row.get("node") else ""
                    say(f"реплика {row['replica'][-8:]}, ранг {row['rank']}{where}: {row['state']}"
                        + (f", {row['error']}" if row.get("error") else ""))
                    if row.get("unavailable"):
                        say(f"  {row['unavailable']}")
                    for line in str(row.get("text") or "").splitlines():
                        say(f"  {line}")
                return
            if action == "set":
                changes = {}
                if args.summary is not None:
                    changes["summary"] = args.summary
                if args.free:
                    changes["price"] = {}
                elif args.price:
                    changes["price"] = ops.price_of(args.price)
                if args.always:
                    changes.update(min_replicas=1, max_replicas=max(1, entry["max_replicas"]))
                elif args.sleep:
                    changes["min_replicas"] = 0
                if args.own:
                    changes["contours"] = ["own"]
                elif args.network:
                    changes["contours"] = None
                if getattr(args, "weights_version", None):
                    wanted = args.weights_version.strip().lower()
                    if wanted != "latest" and not wanted.isdigit():
                        raise Stop("--weights-version: номер версии записи весов или latest")
                    changes["weights_version"] = wanted if wanted == "latest" else int(wanted)
                if args.engine_version:
                    version = args.engine_version.strip().lower()
                    if version != "latest" and not version.isdigit():
                        raise Stop("--engine-version: номер версии или latest")
                    changes["engine_version"] = version if version == "latest" else int(version)
                if args.node is not None:
                    changes["own_node"] = args.node      # пустая строка убирает выбор
                if args.set and action == "set":
                    # Поля движка: меняются вместе с версией или сами по себе;
                    # `имя=` убирает поле.
                    changes["fields"] = {key: (None if value == "" else value)
                                         for key, value in ops.options_of(args.set).items()}
                if not changes:
                    raise Stop("что поменять? --summary, --price, --free, --always, "
                               "--sleep, --own, --network, --node, --engine-version, "
                               "--weights-version или --set")
                entry = looma.entries.update(entry["id"], changes)
            elif action == "publish":
                entry = looma.entries.publish(entry["id"])
                say("отправлена на проверку площадки; до одобрения её зовёте только вы"
                    if entry.get("visibility") != "public" else "уже опубликована")
            elif action == "unpublish":
                entry = looma.entries.unpublish(entry["id"])
                say("снята с публикации: зовёте только вы")
            elif action == "delete":
                if not args.yes:
                    raise Stop(f"удаление {entry['label']} необратимо: сервисы, которые её "
                               "зовут, начнут получать отказ. Подтвердите флагом --yes")
                gone = looma.entries.delete(entry["id"])
                say(f"{entry['label']} удалена" + (
                    f"; зависимых окружений и адресов: {gone['dependents']}"
                    if gone.get("dependents") else ""))
                return
            for line in _model_lines(entry, _entry_environment(looma, entry)):
                say(line)
    except ops.OpError as exc:
        raise Stop(str(exc)) from None


def cmd_node(args) -> None:
    looma = _looma(args)
    action, name = args.action, args.name
    try:
        if action == "list":
            doc = looma.nodes.mine()
            if not doc["nodes"]:
                say("своих узлов нет: `looma node connect` даст команду для машины с "
                    "видеокартой")
                return
            for node in doc["nodes"]:
                for line in ops.node_lines(node):
                    say(line)
        elif action == "connect":
            made = looma.nodes.connect(args.label or name or "")
            say(f"узел {made.get('node_id')}: запустите команду на машине с видеокартой "
                "(нужны драйвер NVIDIA, Docker и NVIDIA Container Toolkit). В команде ключ: "
                "он показывается один раз, не публикуйте его")
            say("")
            say(made["command"])
            say("")
            say("через минуту узел будет на связи: `looma node list`")
        elif action in ("show", "rename", "disconnect", "forget"):
            if not name:
                raise Stop(f"какой узел? looma node {action} <узел>")
            node = looma.nodes.find(name)
            if node is None:
                raise Stop(f"узла {name!r} у вас нет: `looma node list` покажет свои")
            if action == "rename":
                if not args.label:
                    raise Stop("как назвать? looma node rename <узел> --label «название»")
                node = looma.nodes.rename(node["node_id"], args.label)
            elif action == "disconnect":
                if not args.yes:
                    raise Stop(f"узел {node['node_id']} отключится, работа на нём снимется, ключ "
                               "перестанет действовать. Подтвердите флагом --yes")
                looma.nodes.disconnect(node["key_id"])
                say(f"узел {node['node_id']} отключён, ключ отозван")
                return
            elif action == "forget":
                looma.nodes.forget(node["node_id"])
                say(f"узел {node['node_id']} убран из списка")
                return
            for line in ops.node_lines(node):
                say(line)
    except ops.OpError as exc:
        raise Stop(str(exc)) from None


def _body_of(args):
    if args.data_file:
        return Path(args.data_file).read_bytes()
    if args.data is None:
        return None
    try:
        return json.loads(args.data)
    except ValueError:
        return args.data


def _write_or_say(content: bytes, out: Optional[str], content_type: str = "") -> None:
    if out:
        Path(out).write_bytes(content)
        say(f"сохранено: {out} ({len(content)} байт)")
        return
    text = content.decode("utf-8", errors="replace")
    if "\ufffd" in text or (content_type and not content_type.startswith(
            ("text/", "application/json"))):
        say(f"{len(content)} байт {content_type or ''}: сохраните в файл флагом --out")
        return
    say(text)


def cmd_call(args) -> None:
    """Пробный вызов модели своим ключом: чат, изображение или свой API."""
    looma = _looma(args)
    model = args.model
    # Закреплённая сборка модели (шаг 5): ответит только она.
    pin = {"build": args.build} if getattr(args, "build", None) else {}
    if args.wait_not and (args.image is not None or args.video is not None):
        # `--image`/`--video` с `--async`: задание, как у рода из каталога
        # (ревью третьего круга, п. 20).
        kind = "image" if args.image is not None else "video"
        body = {"model": model, "prompt": (args.image if kind == "image" else args.video) or "",
                **pin}
        if kind == "image" and args.source:
            from loomafloat.client import _data_url

            body["images"] = [_data_url(item) for item in args.source]
        job = looma.job_create(kind, body)
        for line in ops.job_lines(job.doc):
            say(line)
        say(f"дождаться и забрать: `looma job {job.id} --wait --out .` (файл ляжет в "
            "текущую папку под номером задания)")
        return
    if args.wait_not and (args.embed is not None or args.rerank is not None):
        raise Stop("--async не поддерживается для --embed и --rerank")
    if getattr(args, "embed", None) is not None:
        vectors = looma.embed(model, args.embed or args.text or "", **pin)
        say(f"векторов {len(vectors)}, длина {len(vectors[0]) if vectors else 0}")
        if args.out:
            _write_or_say(json.dumps(vectors).encode(), args.out)
        elif vectors:
            say(f"  {vectors[0][:4]}…")
        return
    if getattr(args, "rerank", None) is not None:
        if not args.doc:
            raise Stop("rerank: документы --doc текст, можно несколько раз")
        for row in looma.rerank(model, args.rerank, args.doc, **pin):
            say(f"  {row['relevance_score']:.4f}  {args.doc[row['index']][:80]}")
        return
    auto_body = None
    if args.image is None and args.video is None and args.path is None \
            and args.data is None and not args.data_file:
        # Без флагов берём основной протокол из каталога.
        kind = ops.kind_of(looma, model)
        if args.wait_not and kind not in ("image", "video", "api"):
            raise Stop(f"{model}: --async не поддерживается для {kind}")
        if kind in ("embedding", "rerank"):
            if kind == "embedding" or not args.doc:
                if kind == "rerank":
                    raise Stop(f"{model} отвечает rerank: `looma call {model} --rerank "
                               "\"запрос\" --doc текст --doc текст`")
                args.embed = args.text or ""
                return cmd_call(args)
            args.rerank = args.text or ""
            return cmd_call(args)
        if kind in ("image", "video") and args.wait_not:
            # `--async` у изображения или видео: задание, ответ потом
            # (`looma job <номер> --out файл`).
            body = {"model": model, "prompt": args.text or "",
                    **pin}
            job = looma.job_create(kind, body)
            for line in ops.job_lines(job.doc):
                say(line)
            say(f"дождаться и забрать: `looma job {job.id} --wait --out .` (файл ляжет в "
                "текущую папку под номером задания)")
            return
        if kind == "image":
            args.image = args.text or ""
        elif kind == "video":
            args.video = args.text or ""
        elif kind == "api":
            args.path = "/"
            auto_body = args.text or None
    if args.image is not None:
        pngs = looma.image(model, args.image, images=args.source or None,
                           **pin)
        out = args.out or "image.png"
        Path(out).write_bytes(pngs[0])
        say(f"изображение: {out}")
        return
    if args.video is not None:
        say("задание на видео поставлено; спящая модель сначала поднимается, это минуты")
        job = looma.video(model, args.video, wait=True, **pin)
        data = job.content()
        out = args.out or "video" + _video_suffix(data)
        Path(out).write_bytes(data)
        seconds = job.doc.get("seconds")
        say(f"видео: {out}" + (f", {seconds} с" if seconds else ""))
        return
    if args.path is not None or args.data is not None or args.data_file or args.wait_not:
        headers = dict(item.split(":", 1) for item in args.header or [] if ":" in item)
        headers = {k.strip(): v.strip() for k, v in headers.items()}
        answer = looma.run(model, args.path or "/", method=args.method,
                           body=auto_body if auto_body is not None else _body_of(args),
                           headers=headers, wait=not args.wait_not, **pin)
        if hasattr(answer, "doc"):
            for line in ops.job_lines(answer.doc):
                say(line)
            say(f"дождаться и забрать: `looma job {answer.id} --wait --out результат`")
            return
        say(f"ответ {answer.status}" + (f", единиц {answer.headers['x-looma-units']}"
                                        if answer.headers.get("x-looma-units") else ""))
        _write_or_say(answer.content, args.out, answer.headers.get("content-type", ""))
        return
    prompt = args.text or "Привет! Ответь одним словом."
    if model.startswith("methods/"):
        say(looma.chat(model, prompt, **pin))
        return
    pieces = looma.chat_stream(model, prompt, **pin)
    for piece in pieces:
        sys.stdout.write(piece)
        sys.stdout.flush()
    say("")


def _how_to_use(made: dict) -> str:
    """Как взять движок или расширение: движок сам сборка, расширение входит в
    сборку вместе с движком, набор узлов ComfyUI использует граф
    (`looma comfy inspect` подставляет его сам)."""
    ref = made["ref"]
    if made.get("kind") != "extension":
        return (f"это сборка {ref}: модель на ней `looma model add <имя> --engine {ref}`, "
                f"к модели сети `looma build attach <модель> {ref}`")
    if any(v.get("extends") == ops.COMFY_ENGINE for v in made.get("versions") or []):
        return (f"входит в сборку ComfyUI: `looma build add <имя> --engine looma/comfyui "
                f"--ext {ref}`, граф закрепляют за ней (`--build`). `looma comfy "
                "inspect` подставляет открытые наборы сам")
    return f"входит в сборку с движком: `looma build add <имя> --engine <движок> --ext {ref}`"


def _video_suffix(data: bytes) -> str:
    """Расширение файла видео по его началу: модели отдают MP4, WebM или GIF."""
    if data[:4] == b"GIF8":
        return ".gif"
    if data[:4] == b"\x1aE\xdf\xa3":
        return ".webm"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return ".mp4"


_out_path = ops.out_path


def cmd_job(args) -> None:
    looma = _looma(args)
    job = looma.job(args.id)
    if args.cancel:
        job.cancel()
        say(f"{job.id}: {job.status}")
        return
    if args.wait or args.out:
        last = None
        while job.status not in job.DONE:
            if job.progress != last and job.progress is not None:
                say(f"{job.id}: {job.status}, {job.progress}%")
                last = job.progress
            time.sleep(5)
            job.refresh()
    for line in ops.job_lines(job.doc):
        say(line)
    result = job.doc.get("result") or {}
    if args.out and result.get("outputs"):
        # Выходы графа и движка файлами: в папку `--out`.
        for path in job.save_outputs(Path(args.out)):
            say(f"  {path}")
    elif args.out and has_job_result(job.doc):
        data = job.content()
        _write_or_say(data, str(_out_path(args.out, job.id, data,
                                          result.get("content_type") or "")),
                      result.get("content_type") or "")
    elif args.out and job.doc.get("type") == "method":
        raise Stop("у метода нет сохранённого ответа")


def cmd_income(args) -> None:
    looma = _looma(args)
    for line in ops.income_lines(looma.income(args.period)):
        say(line)


def cmd_skill(args) -> None:
    if args.action == "path":
        say(str(ops.skills_root()))
        return
    agents = args.agent or ["claude"]
    project = Path(args.project) if args.project else None
    for agent in agents:
        try:
            placed = ops.install_skills(agent, project)
        except ops.OpError as exc:
            raise Stop(str(exc)) from None
        for path in placed:
            say(f"{agent}: {path}")
    say("агент подхватит skills в новой сессии")


# ------------------------------------------------------------- деплой
def cmd_deploy(args) -> None:
    looma = _looma(args)
    root = _here(Path(args.dir or "."))
    try:
        result = ops.deploy(looma, root, app=args.app, promote=args.promote,
                            wait=not args.no_wait, on_progress=_progress())
    except (ops.OpError, PackError) as exc:
        raise Stop(str(exc)) from None
    number = result["release"]
    if result["skipped_links"]:
        say(f"ссылки не вошли в архив: {', '.join(result['skipped_links'][:5])}")
    if args.no_wait:
        say(f"релиз {number} собирается: `looma releases` покажет, чем кончилось")
        return
    if result["status"] != "ready":
        say(f"релиз {number} не собрался за {result['build_seconds']} с: {result.get('error')}")
        say("--- хвост лога релиза:")
        say("\n".join(result.get("log_tail", "").splitlines()[-30:]))
        raise Stop("релиз не собрался")
    say(f"релиз {number} собран за {result['build_seconds']} с и стоит на staging"
        + (f": {result['staging_url']}" if result.get("staging_url") else ""))
    _show_methods(result.get("staging_methods", []))
    if result.get("promoted"):
        say("и переведён на prod" + (f": {result['prod_url']}" if result.get("prod_url") else ""))
        _show_methods(result.get("prod_methods", []))
    else:
        say("на prod: `looma promote`")


def _stop_on_signals() -> dict:
    """Закрыли терминал или прислали SIGTERM — остановиться, как по Ctrl+C:
    процессы сервиса не должны остаться без хозяина. Вернуть — что было."""
    def stop(_signum, _frame):
        raise KeyboardInterrupt
    before = {}
    for name in ("SIGTERM", "SIGHUP"):
        if hasattr(signal, name):
            before[name] = signal.signal(getattr(signal, name), stop)
    return before


def cmd_dev(args) -> None:
    looma = _looma(args)
    before = _stop_on_signals()
    try:
        _dev(looma, args)
    finally:
        for name, handler in before.items():
            signal.signal(getattr(signal, name), handler)


def _dev(looma: Looma, args) -> None:
    root = _here(Path(args.dir))
    try:
        if args.action == "down":
            dev.down(looma, root, wipe=args.wipe, say=say)
            return
        if args.action == "env":
            # Пояснения — в stderr: `eval "$(looma dev env)"` получает только export.
            for line in dev.env_lines(looma, root, args.process, with_data=not args.no_data,
                                      say=lambda text: print(text, file=sys.stderr, flush=True)):
                print(line)
            return
        if args.action == "run":
            if not args.process:
                raise Stop("какой процесс? `looma dev run <процесс>`")
            code = dev.run_once(looma, root, args.process, docker_mode=args.docker,
                                with_data=not args.no_data, say=say)
        else:
            only = [x.strip() for x in args.only.split(",") if x.strip()] if args.only else None
            code = dev.up(looma, root, docker_mode=args.docker, with_data=not args.no_data,
                          only=only, say=say)
    except (dev.DevError, PackError) as exc:
        raise Stop(str(exc)) from None
    if code:
        raise Stop(f"процесс завершился с кодом {code}")


def _progress():
    """Ход деплоя строками, без повторов «ещё собирается»."""
    last = {"text": ""}

    def show(text: str) -> None:
        if text != last["text"] and "ещё собирается" not in text:
            say(text)
        last["text"] = text
    return show


def cmd_releases(args) -> None:
    name = _app_name(args)
    for r in _looma(args).apps.releases(name):
        say(f"{r['number']:>4}  {r['status']:<9} {_when(r.get('created_at'))}  "
            f"{(r.get('error') or '')[:90]}")


# ------------------------------------------------------- состояние
def _show_methods(methods: list) -> None:
    for method in methods:
        mode = " · фоновое задание" if method["mode"] == "job" else ""
        say(f"  POST {method['path']}{mode}")


def cmd_status(args) -> None:
    name = _app_name(args)
    app = _looma(args).apps.get(name)
    tls = app.get("tls") or {}
    say(f"{app['name']} ({app['id']}) · адрес {app.get('slug')} · сертификат: {tls.get('state', '—')}"
        + (f" ({tls.get('error')})" if tls.get("error") else ""))
    for env in app.get("environments") or []:
        say(f"\n{env['environment']}: релиз {env.get('release') or '—'} · {env['state']} · "
            f"{env.get('url') or ''}")
        _show_methods(ops.method_routes(app, env["environment"]))
        for p in env.get("processes") or []:
            extra = []
            if p.get("restarts"):
                extra.append(f"падений {p['restarts']}")
            if p.get("next_run_at"):
                extra.append(f"следующий запуск {_when(p['next_run_at'])}")
            if p.get("last_exit"):
                extra.append(p["last_exit"][:70])
            say(f"  {p['process']}#{p['instance']} {p['kind']:<6} {p['state']:<9} "
                + " · ".join(extra))


def cmd_apps(args) -> None:
    rows = _looma(args).apps.list()
    if not rows:
        say("сервисов нет: `looma init`, потом `looma deploy`")
    for a in rows:
        say(f"{a['name']:<24} staging {a.get('staging_release') or '—':<4} "
            f"prod {a.get('prod_release') or '—':<4} {(a.get('urls') or {}).get('prod') or ''}")


def _default_process(looma: Looma, name: str, environment: str) -> str:
    rows = looma.apps.processes(name, environment)
    names = [p["process"] for p in rows]
    if not names:
        raise Stop(f"на {environment} у {name} нет запущенных процессов "
                   "(веб мог заснуть: откройте адрес, он проснётся)")
    return "web" if "web" in names else names[0]


def cmd_logs(args) -> None:
    name = _app_name(args)
    looma = _looma(args)
    process = args.process or _default_process(looma, name, args.env)
    seen = ""
    while True:
        text = looma.apps.logs(name, process, environment=args.env, instance=args.instance,
                               tail=args.tail)
        if not seen:
            sys.stdout.write(text if text.endswith("\n") or not text else text + "\n")
        elif text != seen:
            # Новое — то, что после уже показанного хвоста.
            overlap = seen[-2000:]
            index = text.rfind(overlap) if overlap else -1
            fresh = text[index + len(overlap):] if index >= 0 else text
            if fresh:
                sys.stdout.write(fresh if fresh.endswith("\n") else fresh + "\n")
        sys.stdout.flush()
        seen = text
        if not args.follow:
            return
        time.sleep(3)


# --------------------------------------------------------- окружения
def cmd_method(args) -> None:
    raw = Path(args.file).read_bytes() if args.file else args.data.encode()
    answer = _looma(args).method(args.slug, args.name, args.version, raw,
                                 environment=args.env, content_type=args.content_type,
                                 retry_key=args.retry_key, max_price=args.max_price)
    sys.stdout.buffer.write(answer.content)


def cmd_promote(args) -> None:
    name = _app_name(args)
    app = _looma(args).apps.promote(name, args.release)
    url = (app.get("urls") or {}).get("prod")
    say(f"на prod релиз {app['prod_release']}" + (f": {url}" if url else ""))
    _show_methods(ops.method_routes(app, "prod"))


def cmd_rollback(args) -> None:
    name = _app_name(args)
    app = _looma(args).apps.rollback(name, args.env)
    field = "prod_release" if args.env == "prod" else "staging_release"
    say(f"на {args.env} снова релиз {app[field]}")
    _show_methods(ops.method_routes(app, args.env))


def cmd_stop(args) -> None:
    name = _app_name(args)
    _looma(args).apps.stop(name, args.env)
    say(f"{name}: {args.env or 'оба окружения'} остановлены; запустить: "
        "`looma promote` или `looma deploy`")


def cmd_restart(args) -> None:
    name = _app_name(args)
    try:
        rows = _looma(args).apps.restart(name, args.process, args.env)
    except LoomaError as exc:
        if exc.status == 404 and args.process == "web":
            say(f"web на {args.env} спит и проснётся первым запросом, уже с новыми секретами")
            return
        raise
    for p in rows:
        if p["process"] == args.process:
            say(f"{p['process']}#{p['instance']}: {p['state']}")


def cmd_open(args) -> None:
    name = _app_name(args)
    url = (_looma(args).apps.get(name).get("urls") or {}).get(args.env)
    if not url:
        raise Stop("адреса нет: у платформы не настроен домен сервисов")
    say(url)
    if not args.print_only:
        webbrowser.open(url)


def cmd_secrets(args) -> None:
    name = _app_name(args)
    looma = _looma(args)
    if args.action == "set":
        values = {}
        for pair in args.items:
            key, sep, value = pair.partition("=")
            if not sep:
                raise Stop(f"{pair!r}: нужно ИМЯ=значение")
            values[key] = value
        if not values:
            raise Stop("что поставить? looma secrets set ИМЯ=значение")
        rows = looma.apps.set_secrets(name, values)
        say(f"поставлено: {', '.join(values)}; процессы увидят их при перезапуске")
    elif args.action == "unset":
        if not args.items:
            raise Stop("что убрать? looma secrets unset ИМЯ")
        rows = looma.apps.set_secrets(name, {k: None for k in args.items})
        say(f"убрано: {', '.join(args.items)}")
    else:
        rows = looma.apps.secrets(name)
    for row in rows:
        say(f"  {row['name']:<32} {_when(row.get('updated_at'))}")


def _show_listing(doc: dict) -> None:
    state = ops.listing_state(doc)
    line = f"{state['app']}: {ops.STATES.get(state['state'], state['state'])}"
    if state["in_catalog"]:
        line += f", версия {state['live_version']}" + (f": {state['url']}" if state["url"] else "")
    if state["reason"]:
        line += f" ({state['reason']})"
    say(line)
    if state["pending"]:
        say(f"  на модерации: версия {state['pending']}")
    last = state.get("last_decision")
    if last and last["status"] == "rejected":
        say(f"  отказ по версии {last['version']}: {last['reason']}")


def cmd_stats(args) -> None:
    looma = _looma(args)
    for line in ops.stats_lines(looma.apps.stats(_app_name(args), days=args.days)):
        say(line)


def cmd_publish(args) -> None:
    looma = _looma(args)
    name = _app_name(args)
    doc = looma.apps.publish(name)
    say(f"{name}: страница сервиса и цены из релиза на prod отправлены на модерацию, "
        f"версия {doc['pending']}")
    say("ответ модератора покажет `looma listing`")


def cmd_listing(args) -> None:
    looma = _looma(args)
    _show_listing(looma.apps.listing(_app_name(args)))


def cmd_unpublish(args) -> None:
    looma = _looma(args)
    _show_listing(looma.apps.unpublish(_app_name(args)))
    say("вернуть: `looma publish` (снова через модерацию)")


def cmd_destroy(args) -> None:
    name = _app_name(args)
    if not args.yes:
        raise Stop(f"удаление {name} необратимо: база, бакет и релизы уйдут вместе с ним; "
                   "повторите с --yes")
    _looma(args).apps.delete(name)
    say(f"сервис {name} удалён")


# ---------------------------------------------------------------- MCP
MCP_HELP = """Claude Code:
  claude mcp add --transport stdio --scope user looma -- looma mcp
Codex:
  codex mcp add looma -- looma mcp
GitHub Copilot CLI:
  copilot mcp add looma -- looma mcp
Gemini CLI:
  gemini mcp add -s user looma looma mcp
Cursor (~/.cursor/mcp.json), Claude Code (.mcp.json проекта):
  {"mcpServers": {"looma": {"command": "looma", "args": ["mcp"]}}}
VS Code (.vscode/mcp.json):
  {"servers": {"looma": {"type": "stdio", "command": "looma", "args": ["mcp"]}}}
Ключ тот же, что у CLI: сначала `looma login` (или LOOMA_API_KEY в env сервера).
Skills для агента: `looma skill install --agent <claude|cursor|codex|copilot|gemini|agents>`."""


def cmd_mcp(args) -> None:
    if args.print_config:
        say(MCP_HELP)
        return
    if args.install_skill:
        for path in ops.install_skills("claude"):
            say(f"skill поставлен в {path}")
        say("Claude Code подхватит skills в новой сессии")
        return
    from loomafloat import mcp

    mcp.serve()


# -------------------------------------------------------------- разбор
def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(prog="looma", description="Сервисы на Looma Float из терминала")
    top.add_argument("--version", action="version", version=f"looma {__version__}")
    top.add_argument("--api", help="адрес API (по умолчанию из `looma login`)")
    sub = top.add_subparsers(dest="command", required=True)

    def command(name, handler, help_text, *, app=False):
        p = sub.add_parser(name, help=help_text, description=help_text)
        p.set_defaults(handler=handler)
        if app:
            p.add_argument("--app", help="сервис (по умолчанию из looma.yaml)")
        return p

    p = command("login", cmd_login, "войти: через браузер или ключом проекта")
    p.add_argument("--key", help="ключ проекта (для CI; без него вход через браузер)")
    p.add_argument("--paste", action="store_true", help="вставить ключ вручную")
    p.add_argument("--no-browser", action="store_true", help="не открывать браузер самим")
    command("logout", cmd_logout, "забыть ключ")
    command("whoami", cmd_whoami, "кто я и в каком проекте")

    p = command("init", cmd_init, "заготовка сервиса из шаблона")
    p.add_argument("dir", nargs="?", help="папка (по умолчанию имя шаблона)")
    p.add_argument("--template", "-t", default="hello",
                   help="шаблон: " + ", ".join(ops.SHOWN_TEMPLATES))
    p.add_argument("--name", help="имя сервиса (по умолчанию имя папки)")

    p = command("sdk", cmd_sdk, "положить в проект свежую копию SDK (папка loomafloat/)")
    p.add_argument("dir", nargs="?", default=".", help="папка с looma.yaml (по умолчанию текущая)")

    p = command("dev", cmd_dev, "запустить у себя: база и бакет в Docker, модели зовутся dev-токеном")
    p.add_argument("action", nargs="?", choices=("up", "run", "env", "down"), default="up",
                   help="up: запустить (по умолчанию); run: процесс один раз; "
                        "env: переменные; down: остановить базу и бакет")
    p.add_argument("process", nargs="?", help="процесс для run и env")
    p.add_argument("--dir", default=".", help="папка с looma.yaml (по умолчанию текущая)")
    p.add_argument("--docker", action="store_true",
                   help="процессы в образе, собранном как на платформе")
    p.add_argument("--no-data", action="store_true", help="без базы и бакета (без Docker)")
    p.add_argument("--only", help="какие процессы запустить, через запятую")
    p.add_argument("--wipe", action="store_true", help="down: удалить базу и бакет с данными")

    p = command("assess", cmd_assess, "оценить проект: подойдёт ли площадке и что переделать")
    p.add_argument("dir", nargs="?", default=".", help="папка проекта (по умолчанию текущая)")
    p.add_argument("--json", action="store_true", help="отчёт в JSON")
    p.add_argument("--out", help="сохранить отчёт в файл (Markdown)")

    p = command("port", cmd_port, "Looma-версия проекта в .looma/project: исходник не меняется")
    p.add_argument("action", nargs="?", choices=("init", "status", "sync"), default="status",
                   help="init: скопировать проект в .looma/project, правки переноса идут "
                        "туда; status: что поменял перенос и что изменилось в исходнике; "
                        "sync: принести новые правки исходника слиянием")
    p.add_argument("dir", nargs="?", default=".",
                   help="папка исходного проекта или его .looma/project (по умолчанию текущая)")
    p.add_argument("--json", action="store_true", help="ответ целиком, JSON")

    p = command("validate", cmd_validate, "проверить looma.yaml и проект без релиза")
    p.add_argument("dir", nargs="?", default=".", help="папка с looma.yaml (по умолчанию текущая)")

    p = command("models", cmd_models, "модели каталога: имя, тип, отвечает или спит; с "
                                      "запросом ищет модель по имени или адресу весов")
    p.add_argument("query", nargs="?", default="",
                   help="имя модели или адрес весов HuggingFace (Qwen/Qwen3-8B)")

    p = command("hf", cmd_hf, "аккаунты HuggingFace: подтвердить, что веса ваши, входом "
                              "через HuggingFace")
    p.add_argument("action", nargs="?", default="list", choices=("list", "login", "forget"),
                   help="list: подтверждённые аккаунты; login: подтвердить в браузере "
                        "(нужен вход в кабинет); forget: снять подтверждение")
    p.add_argument("name", nargs="?", help="forget: аккаунт или организация HuggingFace")

    p = command("build", cmd_build, "сборки: движок с расширениями, на каких картах работает; "
                                    "сборки модели, закрепить и присоединить")
    p.add_argument("action", nargs="?", default="list",
                   choices=("list", "show", "add", "set", "attach", "detach"),
                   help="list: сборки (с моделью: сборки модели); show: подробно; add: своя "
                        "сборка из движка и расширений; set: описание, карты, надбавка своей "
                        "сборки или движка; attach: присоединить сборку к модели; detach: "
                        "отцепить")
    p.add_argument("ref", nargs="?",
                   help="list: модель; show, set: автор/сборка; add: имя сборки; attach, "
                        "detach: модель")
    p.add_argument("build", nargs="?", help="attach, detach: сборка (looma/vllm, автор/сборка)")
    p.add_argument("--engine", help="add: движок сборки (looma/comfyui, автор/движок)")
    p.add_argument("--ext", action="append", metavar="автор/набор[@N]",
                   help="add: расширение движка, можно несколько раз")
    p.add_argument("--summary", help="add, set: чем сборка отличается, одна строка")
    p.add_argument("--cards", help="add, set: на каких картах работает, словами (V100; Ada и "
                                   "новее)")
    p.add_argument("--surcharge", nargs="+", metavar="единица=рубли",
                   help="add, set: надбавка, когда сборку закрепляют (out=0.5, call=1); по "
                        "умолчанию ноль")
    p.add_argument("--free", action="store_true", help="set: убрать надбавку")
    p.add_argument("--own", action="store_true",
                   help="attach: своя сборка на своих узлах, отвечает только вам")
    p.add_argument("--name", help="attach --own: имя своей сборки (автор/имя)")
    p.add_argument("--json", action="store_true", help="list, show: ответ API как есть")

    p = command("model", cmd_model, "свои модели в каталоге: веса, адаптер, движок автора")
    p.add_argument("action", nargs="?", default="list",
                   choices=("list", "add", "check", "show", "set", "logs", "publish",
                            "unpublish", "delete", "name", "adapters"),
                   help="list: свои модели (по умолчанию); add: добавить; check: проверить "
                        "веса без запуска; show: подробно; set: описание, цена, "
                        "реплики; logs: лог реплик; publish и unpublish: публикация; "
                        "delete: удалить; name: имя автора; adapters: адаптеры LoRA проекта")
    p.add_argument("name", nargs="?", help="имя модели (у name это имя автора)")
    p.add_argument("--repo", help="add, check: репозиторий весов на HuggingFace (запись весов "
                                  "заведётся сама и закрепит коммит)")
    p.add_argument("--weights", metavar="автор/веса",
                   help="add, check: запись весов (`looma weights`): своя или открытая, можно "
                        "с @версией; вместо --repo")
    p.add_argument("--engine", help="add, check: движок (по умолчанию torch)")
    p.add_argument("--set", action="append", metavar="имя=значение",
                   help="add, check, set: параметр движка, можно несколько раз (stages=2); "
                        "у set пустое значение убирает поле")
    p.add_argument("--weights-version", metavar="номер",
                   help="set: закрепить версию записи весов (номер) или вернуть за свежей "
                        "(latest)")
    p.add_argument("--engine-version", metavar="номер",
                   help="set: перевести модель на другую версию движка автора (номер или "
                        "latest); имя, цена и публикация остаются, реплики заменяются сами")
    p.add_argument("--from", dest="from_", metavar="описание.comfy.yaml",
                   help="check: проверить граф ComfyUI по описанию (graph, output, inputs, "
                        "weights; черновик даёт `looma comfy inspect --write`): встанет ли он "
                        "в сети. Для сохранения графа используйте `looma comfy editor`.")
    p.add_argument("--base", help="add: модель каталога, поверх которой заводится запись")
    p.add_argument("--adapter", help="add: адаптер LoRA (с --base): имя или номер")
    p.add_argument("--summary", help="add, set: одна строка о модели")
    p.add_argument("--price", action="append", metavar="единица=рубли",
                   help="set: цена, можно несколько раз: call за вызов модели со своим API, "
                        "in и out за 1M токенов, image за изображение, second за секунду видео")
    p.add_argument("--free", action="store_true", help="set: убрать цену")
    p.add_argument("--always", action="store_true",
                   help="add, set: держать одну реплику всегда (время карт идёт в расходы)")
    p.add_argument("--sleep", action="store_true",
                   help="set: разрешить модели засыпать без запросов")
    p.add_argument("--own", action="store_true",
                   help="add, set: держать модель только на своих узлах (раздел «Узлы»); "
                        "check: проверить, встанет ли она на своих. Ранги движка с "
                        "топологией раскладываются по всем своим узлам")
    p.add_argument("--node", metavar="узел",
                   help="add, set, check: держать модель на движке автора на этом своём узле "
                        "(`looma node list`), все ранги на нём; у set пустое значение "
                        "убирает выбор")
    p.add_argument("--network", action="store_true",
                   help="set: разрешить модели вставать и на узлы сети")
    p.add_argument("--yes", action="store_true", help="delete: подтвердить удаление")
    p.add_argument("--tail", type=int, default=200, help="logs: сколько строк")

    p = command("weights", cmd_weights, "записи весов: репозиторий HuggingFace или файлы, "
                                        "закреплённые коммитом; из них собираются модели")
    p.add_argument("action", nargs="?", default="list",
                   choices=("list", "add", "show", "open", "close", "rm"),
                   help="list: свои записи, открытые других авторов и свои адаптеры (по "
                        "умолчанию); add: завести запись или закрепить свою заново; show: "
                        "подробно, с версиями; open: открыть другим авторам; close: закрыть; "
                        "rm: убрать (модели на ней работают дальше)")
    p.add_argument("ref", nargs="?",
                   help="add: владелец/репозиторий целиком или владелец/репозиторий/путь/"
                        "файл.safetensors; остальные: автор/веса или имя своей записи")
    p.add_argument("--name", help="add: имя записи (по умолчанию по имени репозитория)")
    p.add_argument("--summary", help="add: одна строка о весах")
    p.add_argument("--revision", metavar="коммит",
                   help="add: коммит, ветка или метка HuggingFace; без него последний")
    p.add_argument("--folder", metavar="папка",
                   help="add с файлом: папка файла в раскладке ComfyUI (checkpoints, loras, vae…)")
    p.add_argument("--open", action="store_true", help="add: сразу открыть другим авторам")
    p.add_argument("--json", action="store_true", help="ответ целиком, JSON")

    p = command("access", cmd_access, "доступы сервисов к вашему каталогу: кому вы разрешили "
                                      "заводить записи, и отзыв")
    p.add_argument("action", nargs="?", default="list", choices=("list", "revoke"),
                   help="list: кому разрешено (по умолчанию); revoke: отозвать доступ, действует "
                        "со следующего запроса сервиса")
    p.add_argument("id", nargs="?", help="revoke: номер доступа из списка")
    p.add_argument("--json", action="store_true", help="ответ целиком, JSON")

    p = command("comfy", cmd_comfy, "граф ComfyUI: разбор, наборы узлов, вызовы черновиков, "
                                    "редактор")
    p.add_argument("action", choices=("inspect", "sets", "runs", "editor"),
                   help="inspect: какие узлы, выход, веса и входы у графа, какие наборы узлов "
                        "он берёт, что поправить; sets: наборы узлов площадки; runs: свои "
                        "вызовы черновиков графов (один подробно и снять: `looma job`); "
                        "editor: открыть редактор ComfyUI площадки в браузере")
    p.add_argument("graph", nargs="?",
                   help="inspect: граф в API-формате (в ComfyUI: Workflow → Export (API)), "
                        "или номер задания cmp_…")
    p.add_argument("--write", metavar="файл.comfy.yaml",
                   help="inspect: записать черновик описания графа (не перезаписывает файл)")
    p.add_argument("--no-wait", action="store_true",
                   help="editor: не открывать браузер, только адрес")
    p.add_argument("--json", action="store_true", help="ответ целиком, JSON")

    p = command("engine", cmd_engine, "свои движки и расширения: на свои узлы без ревью, на "
                                      "ревью для сети, открыть авторам")
    p.set_defaults(usage=p.format_help)
    p.add_argument("action", nargs="?",
                   choices=("run", "try", "submit", "show", "open", "close", "code"),
                   help="run: запустить ранги движка у себя, с каналом между ними вместо "
                        "агента; try: версия из папки на свои узлы, без ревью; submit: подать "
                        "версию из папки на ревью; show: подробно; open: открыть другим "
                        "авторам; close: закрыть; code: код одобренной версии любого движка "
                        "(автор/движок). Свои движки списком: looma build list")
    p.add_argument("name", nargs="?",
                   help="имя движка или расширения; у run, try и submit это папка с "
                        "looma-engine.yaml (по умолчанию текущая); у code это автор/движок")
    p.add_argument("--ranks", type=int,
                   help="run: сколько рангов запустить в пределах topology.ranks (по "
                        "умолчанию наименьшее объявленное)")
    p.add_argument("--port", type=int, default=8000,
                   help="run: порт ранга 0, к нему идут вызовы и /health (по умолчанию 8000)")
    p.add_argument("--python", help="run: Python с пакетами движка для команды `python …` "
                                    "(по умолчанию python3 или python из PATH)")
    p.add_argument("--build", action="store_true",
                   help="run: образ движка собрать здесь по Dockerfile, даже если в "
                        "environment.image есть ref")
    p.add_argument("--weights", metavar="владелец/репозиторий",
                   help="run: репозиторий весов HuggingFace в LOOMA_MODEL, как у модели")
    p.add_argument("--option", action="append", metavar="поле=значение",
                   help="run: параметр запуска в LOOMA_ENGINE_OPTIONS; можно несколько раз")
    p.add_argument("--own", action="store_true",
                   help="submit: версия без ревью, только на свои узлы (как try)")
    p.add_argument("--image-repo", metavar="реестр/путь",
                   help="try, submit: собрать образ по Dockerfile из environment.image здесь "
                        "(docker buildx), отправить в этот репозиторий (ghcr.io/вы/движок) и "
                        "подать по отпечатку. У try по умолчанию из LOOMA_IMAGE_REPO")
    p.add_argument("--arch", action="append", metavar="amd64,arm64",
                   help="try, submit: под какие архитектуры собрать образ (по умолчанию "
                        "amd64); можно через запятую")
    p.add_argument("--origin", help="submit из папки: ссылка на код, если он где-то "
                                    "опубликован (площадка её не проверяет)")
    p.add_argument("--repo", help="submit, по желанию вместо папки: открытый репозиторий "
                                  "на GitHub")
    p.add_argument("--commit", help="submit с --repo: коммит целиком, 40 знаков")
    p.add_argument("--path", help="submit с --repo: папка с looma-engine.yaml, если он не в "
                                  "корне")
    p.add_argument("--file", help="code: показать один файл версии")
    p.add_argument("--number", type=int, help="code: номер версии (по умолчанию последняя "
                                              "одобренная)")
    p.add_argument("--extension", action="store_true",
                   help="submit: это расширение движка (looma-extension.yaml)")
    p.add_argument("--fee", action="append", metavar="единица=рубли",
                   help="submit: доля автора движка с чужих вызовов: call за вызов, in и out "
                        "за 1M токенов; можно несколько раз")

    p = command("node", cmd_node, "свои узлы: машины с видеокартой, подключённые к площадке")
    p.add_argument("action", nargs="?", default="list",
                   choices=("list", "connect", "show", "rename", "disconnect", "forget"),
                   help="list: свои узлы (по умолчанию); connect: ключ и команда для новой "
                        "машины; show: подробно; rename: подпись; disconnect: отключить и "
                        "отозвать ключ; forget: убрать из списка узел не на связи")
    p.add_argument("name", nargs="?", help="узел (имя или подпись)")
    p.add_argument("--label", help="connect, rename: подпись узла")
    p.add_argument("--yes", action="store_true", help="disconnect: подтвердить")

    p = command("call", cmd_call, "пробный вызов модели своим ключом на любом её языке: чат, "
                                  "изображение, видео, эмбеддинги, rerank, свой API, долгое "
                                  "вычисление")
    p.add_argument("model", help="модель: имя из `looma models` или автор/модель")
    p.add_argument("text", nargs="?", help="чат: сообщение")
    p.add_argument("--image", metavar="описание", help="изображение по описанию")
    p.add_argument("--video", metavar="описание",
                   help="видео по описанию: задание, ждёт готовности и сохраняет файл")
    p.add_argument("--embed", metavar="текст",
                   help="эмбеддинги: вектор текста (модель площадки или на движке автора с "
                        "языком embedding)")
    p.add_argument("--rerank", metavar="запрос",
                   help="rerank: документы --doc по убыванию оценки")
    p.add_argument("--doc", action="append", metavar="текст",
                   help="с --rerank: документ, можно несколько раз")
    p.add_argument("--from", dest="source", action="append", metavar="файл",
                   help="с --image: исходное изображение для правки, можно несколько раз")
    p.add_argument("--path", help="свой API: путь у службы, например /tasks?fast=1")
    p.add_argument("--method", default="POST", help="свой API: метод (по умолчанию POST)")
    p.add_argument("--data", help="свой API: тело (JSON уходит как JSON, иначе текстом)")
    p.add_argument("--data-file", help="свой API: тело из файла")
    p.add_argument("--header", action="append", metavar="Имя: значение",
                   help="свой API: заголовок, можно несколько раз")
    p.add_argument("--async", dest="wait_not", action="store_true",
                   help="заданием, ответ потом (`looma job`): свой API, изображение и видео")
    p.add_argument("--build", metavar="сборка",
                   help="закрепить сборку модели (looma/vllm, автор/сборка): ответит только "
                        "она, её реплика поднимется по спросу")
    p.add_argument("--out", help="сохранить ответ в файл")

    p = command("job", cmd_job, "задание: состояние, ожидание, результат, отмена")
    p.add_argument("id", help="номер задания (run_… или вызова черновика cmp_…)")
    p.add_argument("--wait", action="store_true", help="дождаться конца")
    p.add_argument("--out", help="сохранить результат в файл или в папку, под номером "
                                  "задания (ждёт конца)")
    p.add_argument("--cancel", action="store_true", help="снять задание")

    p = command("income", cmd_income, "доход: сервисы, свои модели, движки, узлы")
    p.add_argument("--period", choices=("week", "month", "all"), default="month")

    p = command("check", cmd_check, "запрос к вебу сервиса: код, время, начало ответа",
                app=True)
    p.add_argument("--env", choices=ENVIRONMENTS, default="staging")
    p.add_argument("--path", default="/", help="путь на сайте сервиса")
    p.add_argument("--public", action="store_true",
                   help="по публичному адресу, как гость (иначе через API владельца)")

    p = command("skill", cmd_skill, "skills Looma Float для ИИ-агентов")
    p.add_argument("action", nargs="?", choices=("install", "path"), default="install",
                   help="install: поставить (по умолчанию); path: где лежат")
    p.add_argument("--agent", action="append", choices=tuple(ops.SKILL_DIRS),
                   help="для какого агента (можно несколько раз; по умолчанию claude)")
    p.add_argument("--project", nargs="?", const=".",
                   help="в проект (папку) вместо домашнего каталога")

    p = command("deploy", cmd_deploy, "собрать релиз и поставить на staging", app=True)
    p.add_argument("dir", nargs="?", help="папка с looma.yaml (по умолчанию текущая)")
    p.add_argument("--promote", action="store_true", help="и сразу на prod")
    p.add_argument("--no-wait", action="store_true", help="не ждать, пока релиз соберётся")

    command("releases", cmd_releases, "релизы сервиса", app=True)
    command("status", cmd_status, "окружения, адреса, процессы", app=True)
    command("apps", cmd_apps, "мои сервисы")

    p = command("logs", cmd_logs, "лог процесса", app=True)
    p.add_argument("process", nargs="?", help="процесс (по умолчанию web)")
    p.add_argument("--env", choices=ENVIRONMENTS, default="prod")
    p.add_argument("--instance", type=int, default=0)
    p.add_argument("--tail", type=int, default=200)
    p.add_argument("-f", "--follow", action="store_true", help="следить")

    p = command("method", cmd_method, "вызвать метод сервиса")
    p.add_argument("slug")
    p.add_argument("name")
    p.add_argument("version", type=int)
    data = p.add_mutually_exclusive_group()
    data.add_argument("--data", default="{}", help="тело запроса")
    data.add_argument("--file", help="файл с телом запроса")
    p.add_argument("--content-type", default="application/json")
    p.add_argument("--retry-key", default="", help="ключ повтора одного вызова")
    p.add_argument("--max-price", type=int, default=0, help="максимум за вызов в копейках (по умолчанию 0)")
    p.add_argument("--env", choices=ENVIRONMENTS, default="prod")

    p = command("promote", cmd_promote, "перевести релиз staging (или --release) на prod", app=True)
    p.add_argument("--release", type=int)
    p = command("rollback", cmd_rollback, "вернуть окружение на прошлый релиз", app=True)
    p.add_argument("--env", choices=ENVIRONMENTS, default="prod")
    p = command("stop", cmd_stop, "остановить окружение (или оба)", app=True)
    p.add_argument("--env", choices=ENVIRONMENTS)
    p = command("restart", cmd_restart, "перезапустить процесс; cron: запустить сейчас",
                app=True)
    p.add_argument("process")
    p.add_argument("--env", choices=ENVIRONMENTS, default="prod")
    p = command("open", cmd_open, "открыть адрес сервиса", app=True)
    p.add_argument("--env", choices=ENVIRONMENTS, default="prod")
    p.add_argument("--print-only", action="store_true", help="только напечатать адрес")

    p = command("secrets", cmd_secrets, "секреты процессов", app=True)
    p.add_argument("action", nargs="?", choices=("list", "set", "unset"), default="list")
    p.add_argument("items", nargs="*", help="ИМЯ=значение для set, ИМЯ для unset")

    p = command("stats", cmd_stats, "статистика: запросы, клиенты, события, модели, себестоимость",
                app=True)
    p.add_argument("--days", type=int, default=30, help="за сколько дней (до 90)")
    command("publish", cmd_publish,
            "отправить в маркетплейс страницу сервиса и цены из релиза на prod (через модерацию)",
            app=True)
    command("listing", cmd_listing, "страница сервиса на витрине: опубликована, на модерации, отказ",
            app=True)
    command("unpublish", cmd_unpublish, "снять страницу сервиса с витрины", app=True)

    p = command("mcp", cmd_mcp, "MCP-сервер для Claude Code, Cursor и других агентов (stdio)")
    p.add_argument("--print-config", action="store_true", help="как подключить к агенту")
    p.add_argument("--install-skill", action="store_true",
                   help="поставить skills для Claude Code (то же, что `looma skill install`)")

    p = command("destroy", cmd_destroy, "удалить сервис со всеми данными", app=True)
    p.add_argument("--yes", action="store_true")
    return top


def main(argv: Optional[List[str]] = None) -> int:
    args = parser().parse_args(argv)
    try:
        args.handler(args)
    except (Stop, ops.OpError) as exc:
        print(f"looma: {exc}", file=sys.stderr)
        return 1
    except LoomaError as exc:
        print(f"looma: {exc.message}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
