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
    looma recipe add …             рецепт: настройка поверх модели или граф ComfyUI, зовут по имени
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
from loomafloat.client import Looma
from loomafloat.http import LoomaError
from loomafloat.pack import MANIFEST, PackError, manifest_name

ENVIRONMENTS = ("prod", "staging")
#: Движок площадки, расширения которого — наборы узлов ComfyUI.
COMFYUI_ENGINE = "looma/comfyui"


class Stop(Exception):
    """Остановиться с понятной причиной (код 1)."""


def say(text: str = "") -> None:
    print(text, flush=True)


def _looma(args) -> Looma:
    looma = Looma(api_url=getattr(args, "api", None))
    looma.key = config.user_key()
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
    looma.key = config.user_key()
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
        state = "спит" if m.get("status") == "cold" else "отвечает"
        context = f" · контекст {m['context']}" if m.get("context") else ""
        vector = f" · вектор {m['dimensions']}" if m.get("dimensions") else ""
        # Рецепт своих реплик не держит: отвечает модель под ним.
        over = f" · рецепт на {m['base']}" if m.get("form") in ("recipe", "light") else ""
        # Прежние имена модели работают вторыми (шаг 4 перехода).
        also = f" · прежнее имя {', '.join(m['aliases'])}" if m.get("aliases") else ""
        # Сборки модели (шаг 5): обычный вызов идёт на любую.
        builds = m.get("builds") or []
        built = f" · сборки {', '.join(builds)}" if len(builds) > 1 else ""
        say(f"{m['id']:<{width}}  {m.get('kind') or 'text':<9} {state}{context}{vector}{over}"
            + also + built + ops.model_price_text(m))
    say("в манифесте модель указывают по имени: gpu: { шаг: { model: <имя> } }")


def _model_lines(entry: dict) -> list:
    """Своя модель подробно — строками для человека."""
    row = ops.entry_row(entry)
    lines = [f"{row['name']}: {row['form']}, {row['kind']}, "
             f"{ops.ENTRY_STATES.get(row['status'], row['status'])}, {row['publication']}"]
    if row.get("summary"):
        lines.append(f"  описание: {row['summary']}")
    if entry.get("form") == "light":
        lines.append(f"  работает на: {row['base']} (своих реплик нет)")
    else:
        if row.get("engine"):
            lines.append(f"  движок: {row['engine']}, версия {row.get('engine_version')}")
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
        if (entry.get("recipe") or {}).get("adapter"):
            lines.append(f"  адаптер: {entry['recipe']['adapter']}")
        replicas = row["replicas"]
        lines.append(f"  реплики: работает {replicas['running']}, держать всегда "
                     f"{replicas['min']}")
        if (entry.get("recipe") or {}).get("recipe_ref"):
            # Рецепт модели и его версия (граф ComfyUI, поля движка).
            lines.append(f"  рецепт: {entry['recipe']['recipe_ref']} (looma recipe show "
                         f"{entry['recipe']['recipe_ref'].split('@')[0]})")
        if (entry.get("recipe") or {}).get("own_node"):
            lines.append(f"  узел: только {entry['recipe']['own_node']}")
        elif row.get("own_nodes"):
            lines.append("  узлы: только свои")
    lines.append(f"  цена: {ops.entry_price(entry)}")
    if row.get("note"):
        lines.append(f"  внимание: {row['note']}")
    if row.get("review_note"):
        lines.append(f"  отклонена: {row['review_note']}")
    change = row.get("change") or {}
    if change.get("status") == "pending":
        lines.append("  правка на проверке площадки: до одобрения модель работает на прежнем "
                     f"рецепте ({', '.join(change.get('changes') or []) or 'граф'})")
    elif change.get("status") == "rejected":
        lines.append(f"  правку отклонили: {change.get('reason') or 'причина не указана'}; "
                     "модель на прежнем рецепте")
    return lines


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
    if args.action in ("run", "runs", "cancel"):
        return _comfy_runs(looma, args)
    if args.action == "weights":
        return _comfy_weights(looma, args)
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
        say("узлы: ядро и открытые наборы; веса загрузчиков: `looma comfy weights`; каждый "
            "«Запустить» зовёт граф черновиком рецепта вкладки, вызовы видно в `looma comfy "
            "runs`; меню Looma Float в редакторе: «Опубликовать» (граф зовут по имени, "
            "автор/граф, цена за вызов) и «Открыть авторам» (граф смотрят и копируют)")
        return
    if not args.graph:
        raise Stop("нужен граф: `looma comfy inspect workflow_api.json`, номер задания cmp_… "
                   "или рецепт-граф автор/рецепт")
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
        name = target.name.removesuffix(".comfy.yaml").removesuffix(".yaml") or "имя"
        say(f"черновик описания: {target}. {todo} входы и выход, затем рецепт: "
            f"`looma recipe add {name} --from {target}`; цена за вызов `looma recipe set "
            f"{name} --price call=рубли`, для всех `looma recipe publish {name}`")


RUN_MOVED = ("рецепт в запросе теперь черновик рецепта: свой рецепт пробуют `looma recipe try "
             "<имя> …`, черновик зовут `looma call автор/рецепт@N`. Эта команда уйдёт в "
             "следующем выпуске kit")


def cmd_run(args) -> None:
    """Прежняя команда: обёртка «черновик рабочего рецепта + вызов» на один выпуск."""
    looma = _looma(args)
    try:
        if not args.engine:
            rows = looma.computes(limit=20)
            if not rows:
                say("вызовов этой командой нет: `looma run автор/движок --set поле=значение --input имя=значение`")
            for doc in rows:
                for line in ops.job_lines(doc):
                    say(line)
            return
        if args.recipe and args.set:
            raise Stop("рецепт полями (--set) или записью (--recipe): что-то одно")
        comfy = ops.is_comfy(args.engine)
        if comfy:
            return _comfy_compute(looma, args)
        print(RUN_MOVED, file=sys.stderr)
        if getattr(args, "graph", None) or getattr(args, "weights", None):
            raise Stop("--graph и --weights есть только у графа ComfyUI: `looma run looma/comfyui "
                       "--graph workflow_api.json`")
        recipe = ops.recipe_of(args.set) if args.set else None
        job = looma.compute(args.engine.strip(), recipe=recipe,
                            recipe_ref=ops.recipe_ref(looma, args.recipe) if args.recipe else "",
                            inputs=ops.inputs_of(args.input, args.inputs or ""),
                            files=ops.upload_files(looma, args.file), wait=False)
        say(f"{job.id}: вызов на {args.engine} принят")
        if args.no_wait:
            say(f"дальше: `looma job {job.id} --wait` или `--out файл`")
            return
        last = None
        while job.status not in job.DONE:
            state = (job.status, job.progress)
            if state != last:
                say(f"{job.id}: {job.status}" + (f", {job.progress}%" if job.progress is not None
                                                 else ""))
                last = state
            time.sleep(2)
            job.refresh()
        for line in ops.job_lines(job.doc):
            say(line)
        if (job.doc.get("result") or {}).get("url"):
            _write_or_say(job.content(), args.out,
                          (job.doc.get("result") or {}).get("content_type") or "")
        ref = (job.doc.get("detail") or {}).get("recipe_ref")
        if ref:
            say(f"черновик: {ref}; позвать снова: `looma call {ref}`")
        if job.status == "succeeded":
            tail = f" --recipe {args.recipe}" if args.recipe else "".join(
                f" --set {k}={v}" for k, v in (recipe or {}).items())
            say(f"модель на этом рецепте: `looma model add <имя> --engine {args.engine}{tail}`")
    except (LoomaError, ops.OpError) as exc:
        raise Stop(str(exc)) from None


def _draft_call(looma, model: str, args) -> None:
    """Вызов черновика `автор/рецепт@N`: настройку — как модель (чат,
    изображение, видео по роду модели под ней), поля движка и граф — заданием
    на общих репликах движка; ответ в файл, выходы графа в папку."""
    ref = model.partition("@")[0]
    doc = looma.recipes.get(ref)
    kind = doc.get("kind")
    fields = ops.recipe_of(getattr(args, "input", None)) if getattr(args, "input", None) else None
    if kind == "preset":
        base_kind = doc.get("base_kind") or "text"
        text = getattr(args, "text", None)
        if base_kind == "image" or getattr(args, "image", None) is not None:
            pngs = looma.image(model, getattr(args, "image", None) or text or "",
                               **({"input": fields} if fields else {}))
            out = args.out or "image.png"
            Path(out).write_bytes(pngs[0])
            say(f"изображение: {out}")
            return
        if base_kind == "video" or getattr(args, "video", None) is not None:
            say("задание на видео поставлено; спящая модель сначала поднимается, это минуты")
            job = looma.video(model, getattr(args, "video", None) or text or "", wait=True,
                              **({"input": fields} if fields else {}))
            data = job.content()
            out = args.out or "video" + _video_suffix(data)
            Path(out).write_bytes(data)
            say(f"видео: {out}")
            return
        pieces = looma.chat_stream(model, input=fields) if fields and not text else \
            looma.chat_stream(model, text or "Привет! Ответь одним словом.")
        for piece in pieces:
            sys.stdout.write(piece)
            sys.stdout.flush()
        say("")
        return
    files = ops.upload_files(looma, getattr(args, "file", None))
    job = looma.recipes.call(model, inputs=fields if kind != "graph" else None, files=files,
                             wait=False)
    say(f"{job.id}: черновик {(job.doc.get('detail') or {}).get('recipe_ref') or model} "
        "принят")
    if getattr(args, "no_wait", False):
        say(f"дальше: `looma job {job.id} --wait` или `--out файл`")
        return
    shown = ""
    while True:
        line = ops.compute_state(job.doc)
        if line != shown:
            say(f"  {line}")
            shown = line
        if job.status in job.DONE:
            break
        time.sleep(2)
        job.refresh()
    if job.status != "succeeded":
        raise Stop(f"{job.id}: {ops.compute_state(job.doc)}")
    result = job.doc.get("result") or {}
    if result.get("outputs"):
        out = Path(args.out or f"recipe-{job.id[-8:]}")
        for path in job.save_outputs(out):
            say(f"  {path}")
    elif result.get("url"):
        _write_or_say(job.content(), args.out, result.get("content_type") or "")


def _comfy_compute(looma, args) -> None:
    """Граф ComfyUI прежней командой: граф (или рецепт-граф), веса,
    входные файлы через /v1/files, ход по узлам и шагам, выходы файлами.
    Прежняя команда: граф ложится черновиком рецепта `автор/run-comfyui`."""
    print(RUN_MOVED.replace("Эта команда", "Вызов графа этой командой"), file=sys.stderr)
    if args.set or args.input or getattr(args, "inputs", None):
        raise Stop("у графа ComfyUI входами служат сам граф и файлы: значения подставьте в граф, "
                   "файлы передайте через --file имя=путь")
    graph_file = getattr(args, "graph", None)
    if bool(graph_file) == bool(args.recipe):
        raise Stop("какой граф позвать? --graph workflow_api.json (или описание.comfy.yaml), "
                   "либо --recipe автор/рецепт-граф")
    named = {}
    for item in args.file or []:
        name, sep, path = item.partition("=")
        if not sep or not name.strip() or not path.strip():
            raise Stop(f"--file {item}: нужно имя=путь, имя как в графе (cat.png=./cat.png)")
        named[name.strip()] = path.strip()
    recipe, recipe_ref, graph, files = None, "", None, {}
    if graph_file:
        recipe, source = ops.comfy_run_recipe(graph_file, getattr(args, "weights", "") or "")
        graph, paths = ops.comfy_inputs(recipe["graph"], source.resolve().parent, named)
        recipe["graph"] = graph
    else:
        recipe_ref = ops.recipe_ref(looma, args.recipe)
        paths = {name: Path(path) for name, path in named.items()}
    for name, path in paths.items():
        files[name] = looma.upload(path)["id"]
    if files:
        say(f"входные файлы: {', '.join(sorted(files))}")
    job = looma.compute(ops.COMFY_ENGINE, recipe=recipe, recipe_ref=recipe_ref, files=files,
                        wait=False)
    say(f"вызов {job.id}")
    if args.no_wait:
        say(f"{job.id}: {ops.compute_state(job.doc)}. Ход: `looma job {job.id}`")
        return
    shown = ""
    while True:
        line = ops.compute_state(job.doc)
        if line != shown:
            say(f"  {line}")
            shown = line
        if job.status in job.DONE:
            break
        time.sleep(2)
        job.refresh()
    if getattr(args, "json", False):
        say(json.dumps(job.doc, ensure_ascii=False, indent=2))
    if job.status != "succeeded":
        raise Stop(f"вызов {job.id}: {ops.compute_state(job.doc)}")
    out = Path(args.out or f"comfy-{job.id[-8:]}")
    try:
        saved = job.save_outputs(out)
    except (OSError, LoomaError) as exc:
        raise Stop(f"файлы вызова не сохранились: {exc}") from None
    for path in saved:
        say(f"  {path}")
    if not saved:
        say("  граф ничего не сохранил: у вызова нет файлов")
    try:
        for line in ops.ui_lines(json.loads(job.content()).get("ui") or {}):
            say(line)
    except (LoomaError, ValueError, AttributeError):
        pass
    ref = (job.doc.get("detail") or {}).get("recipe_ref")
    if ref:
        say(f"черновик: {ref}")
    say(f"граф своим рецептом: `looma comfy inspect {job.id} --write имя.comfy.yaml`, затем "
        "`looma recipe add имя --from имя.comfy.yaml`; его зовут по имени автор/имя")


def cmd_recipe(args) -> None:
    """Рецепты: список, show, add, try, set, copy, model, publish, unpublish, open, close,
    rm."""
    looma = _looma(args)
    action, ref = args.action, args.ref
    try:
        if action == "list":
            doc = looma.recipes.view()
            if args.json:
                return say(json.dumps(doc, ensure_ascii=False, indent=2))
            for line in ops.recipe_lines(doc):
                say(line)
            return
        if not ref:
            raise Stop(f"какой рецепт? looma recipe {action} "
                       + ("<имя> --base <модель> --preset файл.json" if action == "add"
                          else "автор/рецепт"))
        if action == "try" and not (args.base or args.engine or args.graph or args.from_):
            # Свежая версия своего рецепта черновиком.
            full = ops.recipe_ref(looma, ref)
            return _draft_call(looma, f"{full.partition('@')[0]}@"
                                      f"{full.partition('@')[2] or 'черновик'}", args)
        if action in ("add", "try"):
            if sum(bool(x) for x in (args.base, args.engine, args.graph or args.from_)) != 1:
                raise Stop("рецепт чего? --base <модель> --preset файл.json (настройка поверх "
                           "модели), --engine автор/движок --set поле=значение (поля движка) "
                           "или --graph граф.json / --from описание.comfy.yaml (граф ComfyUI)")
            graph, described = None, ""
            if args.from_:
                found = ops.read_comfy(args.from_)
                graph, described = found["graph"], found["description"]
            elif args.graph:
                graph = ops.read_graph(args.graph)
            if (args.price or args.free) and args.engine:
                raise Stop("цену задают настройке (надбавка, --base) и графу ComfyUI (за вызов, "
                           "--price call=рубли); рецепт полей публикуют моделью со своей ценой")
            if args.price and not args.base and any(
                    not str(x).startswith("call=") for x in args.price):
                raise Stop("у графа ComfyUI цена за вызов: --price call=рубли")
            if (args.build or args.own) and args.engine:
                raise Stop("сборку закрепляют настройке (--base) и графу ComfyUI (--graph, "
                           "--from); рецепт полей стоит на движке автора")
            if args.own and not (args.graph or args.from_):
                raise Stop("--own у графа ComfyUI: считать на своих узлах. Модель под "
                           "настройкой на своих узлах нужна своя сборка: `looma build attach "
                           "<модель> <сборка> --own`")
            if args.own and not args.build:
                raise Stop("на своих узлах граф считается на названной сборке: --build "
                           "looma/comfyui (ядро без наборов узлов) или своя сборка с наборами "
                           "(`looma build add <имя> --engine looma/comfyui --ext автор/набор`)")
            made = looma.recipes.add(ref, base=args.base or "",
                                     preset=ops.read_preset(args.preset) if args.preset else None,
                                     engine=args.engine or "",
                                     fields=ops.recipe_of(args.set) if args.set else None,
                                     summary=args.summary or "", graph=graph,
                                     description=described,
                                     price=({} if args.free else ops.price_of(args.price))
                                     if (args.price or args.free) else None,
                                     build=args.build or "", own=bool(args.own),
                                     trial=action == "try")
            call = made.get("call") or {}
            if action == "try":
                draft = f"{made['ref']}@{made['version']}"
                say(f"{made['ref']}: версия {made['version']}, зову черновиком {draft}")
                return _draft_call(looma, draft, args)
            if call.get("callable"):
                say(f"{made['ref']}: версия {made['version']}; зовут по имени: "
                    f"gpu: {{ шаг: {{ model: {call.get('label') or made['ref']} }} }}; "
                    f"{ops.recipe_call(made)}, {ops.surcharge_text(call)}")
                if call.get("public") and call.get("live_version") != made.get("version"):
                    say(f"  рецепт опубликован, отвечает версия {call.get('live_version')}; новую "
                        f"для всех: `looma recipe publish {made['ref']}`")
                elif not call.get("public"):
                    say(f"  для всех: `looma recipe publish {made['ref']}` (проверка площадки)")
                if made.get("kind") == "graph" and made.get("build"):
                    say(f"  считает сборка {made['build']}"
                        + (" на ваших узлах" if made.get("own") else ""))
                if made.get("kind") == "graph" and not made.get("output"):
                    say(f"  выход не назван. По имени граф зовут с описанием вызова: "
                        f"`looma comfy inspect {made['ref']} --write {made['name']}.comfy.yaml`, "
                        f"потом `looma recipe add {made['name']} --from {made['name']}.comfy.yaml`")
            else:
                say(f"{made['ref']}: версия {made['version']}, черновик; модель: "
                    f"`looma recipe model {made['ref']} --name <имя>`")
            return
        full = ops.recipe_ref(looma, ref)
        if action == "show":
            doc = looma.recipes.get(full)
            if args.json:
                return say(json.dumps(doc, ensure_ascii=False, indent=2))
            say(f"{doc['ref']}: {ops.RECIPE_KINDS.get(doc.get('kind'), doc.get('kind'))} на "
                f"{doc.get('on')}" + (f" ({doc['summary']})" if doc.get("summary") else ""))
            say(f"  свежая версия {doc.get('version')}"
                + (f", {ops.version_state(doc)}" if doc.get("mine") else "")
                + f"; {ops.recipe_where(doc)}")
            if doc.get("based_on"):
                say(f"  основано на {doc['based_on']['ref']}, версия {doc['based_on']['version']}")
            if (doc.get("made_by") or {}).get("app"):
                say(f"  сделано сервисом {doc['made_by'].get('title') or doc['made_by']['app']}, "
                    "с вашего разрешения")
            call = doc.get("call") or {}
            if call.get("callable"):
                say(f"  зовут по имени {call.get('label') or doc['ref']}: {ops.recipe_call(doc)}"
                    + (f", {ops.surcharge_text(call)}" if doc.get("mine") or call.get("public")
                       else ""))
                if doc.get("mine") and call.get("live_version"):
                    say(f"  по имени отвечает версия {call['live_version']}")
                if doc.get("mine") and call.get("review_note"):
                    say(f"  площадка: {call['review_note']}")
            if doc.get("models"):
                say(f"  модели: {', '.join(doc['models'])}")
            if doc.get("kind") == "graph":
                say("  считает " + (f"сборка {doc['build']}" if doc.get("build")
                                    else "общая сборка ComfyUI (ядро и открытые наборы узлов)")
                    + (" на узлах автора" if doc.get("own") else ""))
                say("  граф: " + ", ".join(x for x in (
                    "API-формат" if doc.get("graph") else "", "формат редактора"
                    if doc.get("workflow") else "") if x)
                    + ("" if doc.get("graph") else "; вызов и черновик ждут API-формат: "
                       "сохраните граф в редакторе ComfyUI снова"))
                content = {k: doc[k] for k in ("output", "inputs", "weights", "extensions")
                           if doc.get(k)}
                if not content.get("output"):
                    say(f"  выход не назван, по имени граф не зовут: `looma comfy inspect "
                        f"{doc['ref']} --write {doc['name']}.comfy.yaml`, потом `looma recipe add "
                        f"{doc['name']} --from {doc['name']}.comfy.yaml`")
            else:
                content = doc.get("preset") if doc.get("kind") == "preset" else doc.get("fields")
            for line in json.dumps(content or {}, ensure_ascii=False, indent=2).splitlines():
                say("    " + line)
            if len(doc.get("versions") or []) > 1:
                say("  версии: " + ", ".join(
                    f"{v['number']} ({ops.version_state(v)})" for v in doc["versions"]))
            return
        if action == "copy":
            made = looma.recipes.copy(full, args.name or "")
            say(f"{made['ref']}: копия {full}; "
                + ("зовите по имени: model: " + made["ref"]
                   if (made.get("call") or {}).get("callable")
                   else f"модель: `looma recipe model {made['ref']} --name <имя>`"))
            return
        if action == "set":
            if args.summary is None and not args.price and not args.free:
                raise Stop("что поменять? --summary, --price единица=рубли или --free")
            doc = looma.recipes.update(full, summary=args.summary,
                                       price=({} if args.free else ops.price_of(args.price))
                                       if (args.price or args.free) else None)
            say(f"{doc['ref']}: {ops.surcharge_text(doc.get('call') or {})}"
                + ("; прежние вызовы остались по прежней цене" if args.price or args.free else ""))
            return
        if action == "model":
            if looma.recipes.get(full).get("kind") == "graph":
                raise Stop(f"граф ComfyUI моделью не делают: его зовут по имени, как модель "
                           f"(gpu: {{ шаг: {{ model: {full.partition('@')[0]} }} }}), считают общие "
                           f"реплики ComfyUI площадки. Цена за вызов: `looma recipe set "
                           f"{full.partition('@')[0]} --price call=рубли`; для всех: `looma recipe "
                           f"publish {full.partition('@')[0]}`. Считать на своих узлах или на "
                           "своей сборке: `looma recipe add <имя> --from описание.comfy.yaml "
                           "--build <сборка> --own`")
            if not args.name:
                raise Stop(f"как назвать модель? looma recipe model {ref} --name <имя>")
            more = {**({"summary": args.summary} if args.summary else {}),
                    **({"weights": ops.weight_ref(looma, args.weights)} if args.weights else {}),
                    **({"repo": args.repo} if args.repo else {}),
                    # Граф ComfyUI: описание вызова из файла, граф из рецепта.
                    **({"description": ops.read_comfy_text(args.from_), "engine": "comfyui"}
                       if args.from_ else {})}
            made = ops.add_entry(looma, {"name": args.name, "recipe": full, **more})
            for line in _model_lines(made):
                say(line)
            say(f"вызвать: gpu: {{ шаг: {{ model: {made['label']} }} }}; для всех: "
                f"`looma model publish {made['label']}`")
            return
        if action == "publish":
            doc = looma.recipes.publish(full)
            call = doc.get("call") or {}
            say(f"{doc['ref']}: " + (
                "уже опубликован" if call.get("public") and call.get("review") != "pending"
                else f"версия {call.get('pending_version')} на проверке площадки; до решения "
                     f"отвечает версия {call.get('live_version')}" if call.get("public")
                else "отправлен на проверку площадки; после неё его зовут все по его цене, "
                     "содержимое остаётся скрытым"))
            return
        if action == "unpublish":
            doc = looma.recipes.unpublish(full)
            say(f"{doc['ref']}: снят с публикации, зовёте только вы")
            return
        if action == "open":
            doc = looma.recipes.open(full)
            say(f"{doc['ref']}: " + ("открыт авторам" if doc.get("visibility") == "public"
                                     else "отправлен на проверку площадки; после неё его увидят "
                                          "целиком и смогут скопировать другие авторы"))
            return
        if action == "close":
            doc = looma.recipes.close(full)
            say(f"{doc['ref']}: содержимое видите только вы; копии других авторов остаются у них")
            return
        if action == "rm":
            gone = looma.recipes.remove(full, force=bool(getattr(args, "force", False)))
            say(f"{gone['ref']} убран: по имени больше не отвечает"
                + (f"; модели на нём ({gone['used_by']}) работают дальше"
                   if gone.get("used_by") else ""))
            return
    except (LoomaError, ops.OpError) as exc:
        raise Stop(str(exc)) from None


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


#: Подсказка `looma comfy weights`: команда осталась обёрткой над записями весов.
WEIGHTS_HINT = ("веса графов ComfyUI это записи весов каталога: `looma weights` (список, add с "
                "--folder, rm), в описании вызова рецепта-графа {entry: автор/веса, file}")


def _comfy_weights(looma, args) -> None:
    """Файлы графов ComfyUI: список, add, rm. Обёртка над записями весов
    (`looma weights`), оставлена для привычки и прежних скриптов."""
    what = (args.graph or "").strip()
    try:
        if what in ("", "list"):
            doc = looma.comfy.weights()
            if args.json:
                return say(json.dumps(doc, ensure_ascii=False, indent=2))
            for line in ops.weights_lines(doc):
                say(line)
            say(WEIGHTS_HINT)
            return
        if what == "add":
            if not args.ref or not args.folder:
                raise Stop("что добавить и куда: `looma comfy weights add владелец/репозиторий/"
                           "файл --folder checkpoints` (папки: checkpoints, diffusion_models, "
                           "loras, vae, text_encoders, clip_vision, controlnet, upscale_models…)")
            made = looma.comfy.add_weight(args.ref, args.folder, revision=args.revision or "")
            if args.json:
                return say(json.dumps(made, ensure_ascii=False, indent=2))
            verb = "закреплён заново" if made.get("updated") else "добавлен"
            say(f"{made['name']} {verb}: {made['folder']}, коммит {made['revision'][:8]}, "
                f"{ops.weights_size(made.get('size'))}. В графе: {made['name']!r}")
            if made.get("entry"):
                say(f"запись весов: {made['entry']}; в описании вызова рецепта-графа "
                    f"{{entry: {made['entry'].split('@')[0]}, file: {made['file']}}}")
            say(WEIGHTS_HINT)
            return
        if what in ("rm", "remove"):
            if not args.ref:
                raise Stop("что убрать: `looma comfy weights rm <номер | владелец/репозиторий/файл>`")
            gone = looma.comfy.remove_weight(args.ref)
            say(f"{gone['name']} убран: запись {str(gone.get('entry') or gone.get('id') or '')}"
                " убрана, модели на ней работают дальше")
            return say(WEIGHTS_HINT)
    except LoomaError as exc:
        raise Stop(str(exc)) from None
    raise Stop(f"weights {what}: бывает список (`looma comfy weights`), add и rm")


def _comfy_runs(looma, args) -> None:
    """Граф без модели прежней командой: run — позвать и дождаться (как `looma
    run looma/comfyui`), runs — свои вызовы черновиков графов или один
    подробно, cancel — снять."""
    try:
        if args.action == "runs":
            if args.graph:
                job = looma.job(args.graph)
                if args.json:
                    return say(json.dumps(job.doc, ensure_ascii=False, indent=2))
                for line in ops.job_lines(job.doc):
                    say(line)
                return
            found = [doc for doc in looma.computes(limit=50)
                     if ops.is_comfy((doc.get("detail") or {}).get("engine"))]
            if args.json:
                return say(json.dumps(found, ensure_ascii=False, indent=2))
            if not found:
                return say("вызовов графов нет: `looma recipe try имя --graph граф.json` или "
                           "`--from описание.comfy.yaml`")
            for doc in found:
                say(f"{doc['id']}  {ops.compute_state(doc)}")
            return
        if args.action == "cancel":
            if not args.graph:
                raise Stop("какое задание снять? `looma comfy cancel cmp_…`")
            job = looma.job(args.graph).cancel()
            return say(ops.compute_state(job.doc))
        if not args.graph:
            raise Stop("нужен граф: `looma run looma/comfyui --graph workflow_api.json "
                       "--weights описание.comfy.yaml` или `--graph описание.comfy.yaml`")
    except (ops.OpError, LoomaError) as exc:
        raise Stop(str(exc)) from None
    # Вызов графа прежней командой: то же, что `looma run looma/comfyui`.
    from types import SimpleNamespace

    _comfy_compute(looma, SimpleNamespace(
        graph=args.graph, weights=args.weights, file=args.file, recipe=None, set=None,
        input=None, inputs=None, out=args.out, no_wait=args.no_wait, json=args.json))


def cmd_engine(args) -> None:
    looma = _looma(args)
    action, name = args.action, args.name
    try:
        if action == "list":
            # Списки сведены в один (решение владельца 03.12.2026): движок это
            # сборка без расширений. Подсказка на один выпуск kit.
            print("списки движков и сборок теперь один: `looma build list` (свой код на ревью "
                  "там же)", file=sys.stderr)
            doc = looma.engines.mine()
            if not doc["layers"]:
                say("своих движков нет. На своих узлах без ревью: `looma engine try <папка>`; "
                    "для сети, через ревью: `looma engine submit <папка>`")
                return
            for layer in doc["layers"]:
                for line in ops.layer_lines(layer):
                    say(line)
        elif action == "try":
            root = Path(name or ".")
            if not looma.engines.mine().get("handle"):
                raise Stop("сначала задайте имя автора, с него начинаются имена движков: "
                           "`looma model name <имя>`")
            try:
                data, kind, files = ops.pack_engine(root)
            except PackError as exc:
                raise Stop(str(exc)) from None
            say(f"папка {root.resolve().name}: {len(files)} файлов, {len(data) // 1024} КБ в архиве")
            made = looma.engines.try_archive(data, kind=kind)
            for line in ops.layer_lines(made):
                say(line)
            version = made.get("submitted")
            say(f"версия {version} без ревью: работает только на ваших узлах. "
                + ("Модель на ней: `looma model add <имя> --engine "
                   f"{made['ref']}` (встанет на свой узел; узлы: `looma node list`). "
                   "Уже есть модель: `looma model set <имя> --engine-version "
                   f"{version}`" if kind == "engine" else _how_to_use(made)))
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
            if github:
                made = looma.engines.submit(repo=args.repo, commit=args.commit,
                                            path=args.path or "",
                                            kind="extension" if args.extension else "engine",
                                            fee=ops.fee_of(args.fee), own=args.own)
            else:
                root = Path(name or ".")
                try:
                    data, kind, files = ops.pack_engine(root)
                except PackError as exc:
                    raise Stop(str(exc)) from None
                say(f"папка {root.resolve().name}: {len(files)} файлов, "
                    f"{len(data) // 1024} КБ в архиве")
                if args.own:
                    made = looma.engines.try_archive(data, kind=kind)
                else:
                    made = looma.engines.submit_archive(data, kind=kind,
                                                        fee=ops.fee_of(args.fee),
                                                        origin=args.origin or "")
            for line in ops.layer_lines(made):
                say(line)
            if args.own:
                say(f"версия {made.get('submitted')} без ревью: работает только на ваших "
                    f"узлах. Её {_how_to_use(made)}")
                return
            image = any(v.get("form") == "image" and v["number"] == made.get("submitted")
                        for v in made.get("versions") or [])
            say((f"версия {made.get('submitted')}: площадка собирает образ, это несколько минут; "
                 "ход виден в `looma engine`. Собранную версию" if image else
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
                # Сборки одной модели: обычный вызов идёт на любую из них.
                found = looma.models(ref)
                if not found:
                    raise Stop(f"модели {ref} в каталоге нет: `looma models {ref}`")
                model = found[0]
                builds = model.get("builds") or []
                if args.json:
                    return say(json.dumps({"model": model["id"], "builds": builds},
                                          ensure_ascii=False, indent=2))
                say(f"{model['id']}: сборки {', '.join(builds) or 'не указаны'}")
                say("обычный вызов идёт на любую из них; закрепить одну: "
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
            if args.own:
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
        names = {entry.get("label"), entry.get("name"), *(entry.get("aliases") or [])}
        for row in entry.get("builds") or []:
            if (model in names and row.get("build") == build) or row.get("label") == build:
                return int(row["id"])
        if entry.get("label") == build and entry.get("model_of"):
            return int(entry["id"])
    return None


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
                over = f" · поверх {row['base']}" if row.get("base") else ""
                say(f"{row['name']:<{width}}  {row['form']:<9} {row['kind']:<9} "
                    f"{ops.ENTRY_STATES.get(row['status'], row['status']):<11} "
                    f"{row['publication']:<16} {ops.entry_price(entry)}{over}")
        elif action == "name":
            known = looma.entries.mine().get("handle") or ""
            if not name:
                say(f"имя автора: {known}" if known else
                    "имя автора не задано: `looma model name <имя>`. С него начинаются имена "
                    "рецептов, сборок и своих весов (`автор/имя`), задаётся один раз")
            elif known:
                raise Stop(f"имя автора уже задано: {known}. Оно не меняется")
            else:
                looma.entries.set_handle(name)
                say(f"имя автора: {name}. Рецепты, сборки и свои веса будут зваться {name}/<имя>; "
                    "модель на весах HuggingFace зовётся адресом весов")
        elif action == "adapters":
            rows = looma.entries.adapters()
            if not rows:
                say("адаптеров нет: адаптер появляется после обучения или загружается файлами")
            for a in rows:
                say(f"{a['name']:<24} обучен на {a['base_model']}")
        elif action == "check" and args.from_:
            found = looma.entries.check({**ops.recipe_of(args.set), **ops.read_comfy(args.from_)})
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
            name = Path(args.from_).name.removesuffix(".comfy.yaml").removesuffix(".yaml")
            say(f"граф заводят рецептом: `looma recipe add {name} --from {args.from_}`")
        elif action == "check":
            if not args.repo and not args.weights and "/" not in (args.engine or ""):
                raise Stop("что проверить? looma model check --weights автор/веса, --repo "
                           "владелец/модель или --from описание.comfy.yaml")
            found = looma.entries.check({**({"repo": args.repo} if args.repo else {}),
                                         **({"weights": ops.weight_ref(looma, args.weights)}
                                            if args.weights else {}),
                                         **({"engine": args.engine} if args.engine else {}),
                                         **ops.recipe_of(args.set)})
            weights = found.get("weights")
            if weights:
                say(f"веса проходят: safetensors, "
                    f"{weights.get('weights_bytes', 0) / 2**30:.1f} ГиБ, своего кода модели нет")
            if found.get("fits"):
                stages = found.get("stages") or 1
                say("модель встанет в сети: " + (f"по частям на {stages} узлах" if stages > 1
                                                 else "целиком на одном узле"))
            else:
                say(f"сейчас модель поставить некуда: {found.get('error')}")
        elif action == "add":
            preset = ops.read_preset(args.preset) if args.preset else None
            payload = ops.entry_payload(
                name=name or "", repo=args.repo or "", engine=args.engine or "",
                recipe=ops.recipe_of(args.set), base=args.base or "", adapter=args.adapter or "",
                preset=preset, summary=args.summary or "", always=args.always, own=args.own,
                node=args.node or "",
                comfy=ops.read_comfy(args.from_) if args.from_ else None,
                weights=ops.weight_ref(looma, args.weights) if args.weights else "",
                from_recipe=ops.recipe_ref(looma, args.recipe) if args.recipe else "")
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
            for line in _model_lines(made):
                say(line)
            if made.get("note"):
                say(made["note"])
            say(f"вызвать: gpu: {{ шаг: {{ model: {made['label']} }} }}; сейчас модель видите "
                f"только вы, для всех: `looma model publish {made['label']}`")
        elif action in ("show", "set", "logs", "publish", "unpublish", "delete"):
            if not name:
                raise Stop(f"какая модель? looma model {action} <имя>")
            if action == "set" and args.preset:
                raise Stop("настройку правят у рецепта: новая версия `looma recipe add "
                           f"<имя> --base <модель> --preset {args.preset}`")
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
                if args.from_:
                    # Граф ComfyUI и его описание: новая ревизия, реплики заменяются по одной.
                    comfy = ops.read_comfy(args.from_)
                    changes.update(description=comfy["description"], graph=comfy["graph"])
                if args.set and action == "set":
                    # Поля движка: меняются вместе с версией или сами по себе;
                    # `имя=` убирает поле.
                    changes["fields"] = {key: (None if value == "" else value)
                                         for key, value in ops.recipe_of(args.set).items()}
                if not changes:
                    raise Stop("что поменять? --summary, --price, --free, --always, "
                               "--sleep, --own, --network, --node, --engine-version, "
                               "--weights-version или --from")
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
                    f"; рецептов, которые на ней работали: {gone['dependents']}"
                    if gone.get("dependents") else ""))
                return
            for line in _model_lines(entry):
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
    if "@" in model and "/" in model.partition("@")[0]:
        try:
            return _draft_call(looma, model, args)
        except (LoomaError, ops.OpError) as exc:
            raise Stop(str(exc)) from None
    if model.strip().lower() == "comfyui":
        raise Stop("comfyui это модель площадки, на которой считаются рецепты-графы: её саму "
                   "не зовут. Зовите рецепт-граф по имени (`looma call автор/рецепт \"описание\"`), "
                   "свой граф пробуйте `looma recipe try <имя> --from описание.comfy.yaml`")
    # Поля входа рецепта (`input`): запрос соберётся по его шаблону.
    fields = ops.recipe_of(args.input) if getattr(args, "input", None) else None
    # Закреплённая сборка модели (шаг 5): ответит только она.
    pin = {"build": args.build} if getattr(args, "build", None) else {}
    if args.wait_not and (args.image is not None or args.video is not None):
        # `--image`/`--video` с `--async`: задание, как у рода из каталога
        # (ревью третьего круга, п. 20).
        kind = "image" if args.image is not None else "video"
        body = {"model": model, "prompt": (args.image if kind == "image" else args.video) or "",
                **({"input": fields} if fields else {}), **pin}
        if kind == "image" and args.source:
            from loomafloat.client import _data_url

            body["images"] = [_data_url(item) for item in args.source]
        job = looma.job_create(kind, body)
        for line in ops.job_lines(job.doc):
            say(line)
        say(f"дождаться и забрать: `looma job {job.id} --wait --out .` (файл ляжет в "
            "текущую папку под номером задания)")
        return
    if args.image is None and args.video is None and args.path is None \
            and args.data is None and not args.data_file:
        # Без флагов: род модели из каталога. Рецепт-граф делает изображение,
        # видео или отвечает своим API, а не чатом.
        kind = _kind_of(looma, model)
        if kind in ("image", "video") and args.wait_not:
            # `--async` у изображения или видео: задание, ответ потом
            # (`looma job <номер> --out файл`).
            body = {"model": model, "prompt": args.text or "",
                    **({"input": fields} if fields else {}), **pin}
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
            if fields is not None:
                args.data = json.dumps(fields, ensure_ascii=False)
                fields = None
    if args.image is not None:
        pngs = looma.image(model, args.image, images=args.source or None,
                           **({"input": fields} if fields else {}), **pin)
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
        answer = looma.run(model, args.path or "/", method=args.method, body=_body_of(args),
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
    if fields and not args.text:
        pieces = looma.chat_stream(model, input=fields, **pin)
    else:
        pieces = looma.chat_stream(model, args.text or "Привет! Ответь одним словом.", **pin)
    for piece in pieces:
        sys.stdout.write(piece)
        sys.stdout.flush()
    say("")


def _kind_of(looma, model: str) -> str:
    """Род модели или рецепта из каталога (`ops.kind_of`)."""
    return ops.kind_of(looma, model)


def _how_to_use(made: dict) -> str:
    """Как взять движок или расширение: движок сам сборка, расширение входит в
    сборку вместе с движком, набор узлов ComfyUI берёт рецепт-граф
    (`looma comfy inspect` подставляет его сам)."""
    ref = made["ref"]
    if made.get("kind") != "extension":
        return (f"это сборка {ref}: модель на ней `looma model add <имя> --engine {ref}`, "
                f"к модели сети `looma build attach <модель> {ref}`")
    if any(v.get("extends") == COMFYUI_ENGINE for v in made.get("versions") or []):
        return (f"входит в сборку ComfyUI: `looma build add <имя> --engine looma/comfyui "
                f"--ext {ref}`, рецепт-граф закрепляют за ней (`--build`). `looma comfy "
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
        say(f"{job.id}: снято")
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
    elif args.out and result.get("url"):
        data = job.content()
        _write_or_say(data, str(_out_path(args.out, job.id, data,
                                          result.get("content_type") or "")),
                      result.get("content_type") or "")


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
    say(f"релиз {number} собран за {result['build_seconds']} с и стоит на staging: "
        f"{result.get('staging_url') or '—'}")
    if result.get("promoted"):
        say(f"и переведён на prod: {result.get('prod_url') or '—'}")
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
def cmd_status(args) -> None:
    name = _app_name(args)
    app = _looma(args).apps.get(name)
    tls = app.get("tls") or {}
    say(f"{app['name']} ({app['id']}) · адрес {app.get('slug')} · сертификат: {tls.get('state', '—')}"
        + (f" ({tls.get('error')})" if tls.get("error") else ""))
    for env in app.get("environments") or []:
        say(f"\n{env['environment']}: релиз {env.get('release') or '—'} · {env['state']} · "
            f"{env.get('url') or ''}")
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
def cmd_promote(args) -> None:
    name = _app_name(args)
    app = _looma(args).apps.promote(name, args.release)
    say(f"на prod релиз {app['prod_release']}: {(app.get('urls') or {}).get('prod') or ''}")


def cmd_rollback(args) -> None:
    name = _app_name(args)
    app = _looma(args).apps.rollback(name, args.env)
    field = "prod_release" if args.env == "prod" else "staging_release"
    say(f"на {args.env} снова релиз {app[field]}")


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
                   help="шаблон: hello, assistant, image-studio, video-studio")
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
                   help="имя модели, прежнее имя или адрес весов HuggingFace (Qwen/Qwen3-8B)")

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
    p.add_argument("--recipe", metavar="автор/рецепт",
                   help="add: своя модель из своего рецепта полей движка (`looma recipe`); "
                        "настройку и граф моделью не делают, их зовут по имени")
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
                        "weights; черновик даёт `looma comfy inspect --write`). Заводят граф "
                        "рецептом: `looma recipe add <имя> --from …`")
    p.add_argument("--base", help="add: модель каталога, поверх которой заводится запись")
    p.add_argument("--adapter", help="add: адаптер LoRA (с --base): имя или номер")
    p.add_argument("--preset", metavar="файл.json",
                   help="больше не нужен: настройку поверх модели заводят рецептом "
                        "(`looma recipe add <имя> --base <модель> --preset файл.json`)")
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
                   help="add, set: держать модель только на своих узлах (раздел «Узлы»)")
    p.add_argument("--node", metavar="узел",
                   help="add, set: держать модель на движке автора на этом своём узле "
                        "(`looma node list`); у set пустое значение убирает выбор")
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

    p = command("run", cmd_run, "прежняя команда, уйдёт в следующем выпуске: рецепт в запросе "
                                "ложится черновиком рабочего рецепта; вместо него `looma "
                                "recipe try`; без движка: свои вызовы этой командой")
    p.add_argument("engine", nargs="?", help="движок автора: автор/движок (runs: true), или "
                                             "looma/comfyui для графа ComfyUI")
    p.add_argument("--graph", metavar="граф.json",
                   help="looma/comfyui: граф в API-формате или описание .comfy.yaml")
    p.add_argument("--weights", metavar="описание.comfy.yaml",
                   help="looma/comfyui с графом JSON: веса из описания графа; без него "
                        "загрузчики берут файлы своих записей весов и общего списка")
    p.add_argument("--set", action="append", metavar="поле=значение",
                   help="поле рецепта (поле движка), можно несколько раз")
    p.add_argument("--recipe", metavar="автор/рецепт",
                   help="рецепт полей записью: свой или открытый, вместо --set")
    p.add_argument("--input", action="append", metavar="имя=значение",
                   help="вход вызова, можно несколько раз")
    p.add_argument("--inputs", metavar="файл.json", help="входы вызова JSON-объектом")
    p.add_argument("--file", action="append", metavar="имя=путь",
                   help="файл для движка, можно несколько раз: служба получит ссылку на него "
                        "под этим именем (X-Looma-Files)")
    p.add_argument("--out", metavar="файл",
                   help="сохранить ответ движка в файл; у looma/comfyui это папка для файлов")
    p.add_argument("--no-wait", action="store_true", help="не ждать, вернуть номер вызова")

    p = command("recipe", cmd_recipe, "рецепты: настройка поверх модели и граф ComfyUI (их зовут "
                                      "по имени, у них цена и публикация), поля движка автора, с "
                                      "версиями; открытые рецепты")
    p.add_argument("action", nargs="?", default="list",
                   choices=("list", "show", "add", "try", "set", "copy", "model", "publish",
                            "unpublish", "open", "close", "rm"),
                   help="list: свои и открытые рецепты (по умолчанию); show: подробно, с "
                        "версиями; add: завести рецепт или новую версию своего; try: то же и "
                        "сразу позвать черновиком (без --base, --engine, --graph: позвать свежую "
                        "версию); set: цена (надбавка у настройки, за вызов у графа) и "
                        "описание; copy: копия открытого рецепта у себя; model: модель из "
                        "рецепта полей; publish: опубликовать, чтобы рецепт звали все "
                        "(через проверку площадки); unpublish: снять с публикации; open: открыть "
                        "авторам, чтобы смотрели и копировали; close: закрыть для авторов; rm: "
                        "убрать")
    p.add_argument("ref", nargs="?",
                   help="add: имя рецепта; остальные: автор/рецепт или имя своего рецепта")
    p.add_argument("--base", help="add: модель каталога, поверх которой настройка")
    p.add_argument("--build", metavar="сборка",
                   help="add с --base: закрепить сборку модели под настройкой (вызов рецепта "
                        "идёт только на неё); только когда нужно её поведение. add графа: "
                        "сборка ComfyUI с наборами узлов вне общей сборки (свой набор без "
                        "ревью, закрытый, прежняя версия)")
    p.add_argument("--own", action="store_true",
                   help="add графа с --build: считать на своих узлах (на них же любой вызов "
                        "опубликованного рецепта)")
    p.add_argument("--preset", metavar="файл.json",
                   help="add: настройка: system, template, inputs, params (у изображений и "
                        "видео prompt)")
    p.add_argument("--engine", metavar="автор/движок", help="add: движок автора для рецепта полей")
    p.add_argument("--set", action="append", metavar="поле=значение",
                   help="add с --engine: поле движка, можно несколько раз")
    p.add_argument("--summary", help="add, set, model: одна строка")
    p.add_argument("--price", nargs="+", metavar="единица=рубли",
                   help="add, set: у настройки надбавка к цене модели, например out=0.5 "
                        "(единицы in, out, image, second); у графа ComfyUI цена за вызов, "
                        "call=3")
    p.add_argument("--free", action="store_true", help="set: без надбавки (у графа бесплатно)")
    p.add_argument("--force", action="store_true",
                   help="rm: убрать и опубликованный рецепт (его зовут клиенты)")
    p.add_argument("--text", help="try у настройки: сообщение для чата или промпт изображения")
    p.add_argument("--input", action="append", metavar="поле=значение",
                   help="try: поле входа настройки или вход движка, можно несколько раз")
    p.add_argument("--file", action="append", metavar="имя=путь",
                   help="try у полей движка или графа: файл, имя как в движке или графе")
    p.add_argument("--out", metavar="файл или папка",
                   help="try: куда сохранить ответ (у графа папка для файлов)")
    p.add_argument("--no-wait", action="store_true", help="try: не ждать задания")
    p.add_argument("--name", help="copy: имя копии; model: имя модели")
    p.add_argument("--weights", metavar="автор/веса",
                   help="model из рецепта полей: запись весов, если движок работает с весами")
    p.add_argument("--repo", help="model из рецепта полей: репозиторий весов")
    p.add_argument("--graph", metavar="граф.json",
                   help="add: граф ComfyUI в API-формате (рецепт-граф)")
    p.add_argument("--from", dest="from_", metavar="описание.comfy.yaml",
                   help="add: граф ComfyUI с описанием вызова (выход, входы, веса): с ним "
                        "граф зовут по имени; описание даёт `looma comfy inspect --write`")
    p.add_argument("--json", action="store_true", help="ответ целиком, JSON")

    p = command("access", cmd_access, "доступы сервисов к вашему каталогу: кому вы разрешили "
                                      "заводить записи, и отзыв")
    p.add_argument("action", nargs="?", default="list", choices=("list", "revoke"),
                   help="list: кому разрешено (по умолчанию); revoke: отозвать доступ, действует "
                        "со следующего запроса сервиса")
    p.add_argument("id", nargs="?", help="revoke: номер доступа из списка")
    p.add_argument("--json", action="store_true", help="ответ целиком, JSON")

    p = command("comfy", cmd_comfy, "граф ComfyUI: разбор, вызовы черновиков, веса, редактор")
    p.add_argument("action", choices=("inspect", "sets", "run", "runs", "cancel", "weights",
                                      "editor"),
                   help="inspect: какие узлы, выход, веса и входы у графа, какие наборы узлов "
                        "он берёт, что поправить; sets: наборы узлов площадки; run: прежняя "
                        "команда, уйдёт в следующем выпуске (вместо неё `looma recipe try`); "
                        "runs: свои вызовы черновиков графов (с номером: один подробно); "
                        "cancel: снять вызов; weights: веса "
                        "редактора (список, add, rm); editor: открыть редактор ComfyUI "
                        "площадки в браузере")
    p.add_argument("graph", nargs="?",
                   help="inspect, run: граф в API-формате (в ComfyUI: Workflow → Export (API)) "
                        "или, у run, описание *.comfy.yaml; inspect: или номер задания cmp_…, "
                        "или рецепт-граф автор/рецепт (граф с площадки, с --write ляжет "
                        "рядом); runs, cancel: номер "
                        "задания cmp_…; weights: add или rm")
    p.add_argument("ref", nargs="?",
                   help="weights add: файл владелец/репозиторий/путь на HuggingFace; weights rm: "
                        "он же или номер из списка")
    p.add_argument("--folder", metavar="папка",
                   help="weights add: папка ComfyUI (checkpoints, loras, vae…) или набора узлов")
    p.add_argument("--revision", metavar="коммит",
                   help="weights add: коммит HuggingFace; без него последний")
    p.add_argument("--write", metavar="файл.comfy.yaml",
                   help="inspect: записать черновик описания графа (не перезаписывает файл)")
    p.add_argument("--weights", metavar="описание.comfy.yaml",
                   help="run: веса графа из его описания (запись весов или repo у каждого "
                        "файла); без него загрузчики берут файлы своих записей весов и общего "
                        "списка (`looma comfy weights`)")
    p.add_argument("--file", action="append", metavar="имя=путь",
                   help="run: входной файл, который граф грузит по имени (LoadImage); файлы с "
                        "такими именами рядом с графом едут сами")
    p.add_argument("--out", metavar="папка", help="run: куда сохранить файлы вызова")
    p.add_argument("--no-wait", action="store_true",
                   help="run: не ждать, вернуть номер; editor: не открывать браузер, только адрес")
    p.add_argument("--json", action="store_true", help="ответ целиком, JSON")

    p = command("engine", cmd_engine, "свои движки и расширения: на свои узлы без ревью, на "
                                      "ревью для сети, открыть авторам")
    p.add_argument("action", nargs="?", default="list",
                   choices=("list", "try", "submit", "show", "open", "close", "code"),
                   help="list: свои движки (по умолчанию); try: версия из папки на свои узлы, "
                        "без ревью; submit: подать версию из папки на ревью; show: подробно; "
                        "open: открыть другим авторам; close: закрыть; code: код "
                        "одобренной версии любого движка (автор/движок)")
    p.add_argument("name", nargs="?",
                   help="имя движка или расширения; у try и submit это папка с "
                        "looma-engine.yaml (по умолчанию текущая); у code это автор/движок")
    p.add_argument("--own", action="store_true",
                   help="submit: версия без ревью, только на свои узлы (как try)")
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

    p = command("call", cmd_call, "пробный вызов модели своим ключом: чат, изображение, свой "
                                  "API, долгое вычисление")
    p.add_argument("model", help="модель: имя из `looma models` или автор/модель")
    p.add_argument("text", nargs="?", help="чат: сообщение")
    p.add_argument("--input", action="append", metavar="поле=значение",
                   help="рецепт со своим входом: значение поля, можно несколько раз; запрос "
                        "соберётся по шаблону рецепта. У черновика полей движка: вход по имени")
    p.add_argument("--file", action="append", metavar="имя=путь",
                   help="черновик полей движка или графа: файл, имя как его называет движок "
                        "или граф")
    p.add_argument("--no-wait", action="store_true",
                   help="черновик полей или графа: не ждать, вернуть номер задания")
    p.add_argument("--image", metavar="описание", help="изображение по описанию")
    p.add_argument("--video", metavar="описание",
                   help="видео по описанию: задание, ждёт готовности и сохраняет файл")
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
    except Stop as exc:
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
