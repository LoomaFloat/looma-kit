"""MCP-сервер Looma Float: сервисы из Claude Code, Cursor и других агентов.

    claude mcp add looma -- looma mcp
    # Cursor: ~/.cursor/mcp.json → {"mcpServers": {"looma": {"command": "looma", "args": ["mcp"]}}}

Протокол — JSON-RPC 2.0 построчно через stdin/stdout (транспорт stdio MCP);
в stdout — только сообщения протокола, всё остальное — в stderr. Ключ — тот
же, что у CLI (`looma login` или `LOOMA_API_KEY`).

Правило для агента — в `instructions`: проверь перед записью, проверь после
записи. Перед деплоем, переводом и откатом — `looma_status`; после — запрос
к адресу (`looma_check`) и лог, если что-то не так.
"""

from __future__ import annotations

import json
import os
import sys
import traceback
from pathlib import Path
from typing import Callable, Dict, Optional

from loomafloat import __version__, config, ops
from loomafloat.client import Looma
from loomafloat.http import LoomaError
from loomafloat.pack import PackError

PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")

INSTRUCTIONS = """Looma Float размещает сервисы, рецепты и модели на видеокартах сети. У
сервиса (аргумент app) два окружения: staging, куда встаёт каждый новый релиз, и prod,
куда релиз попадает только переводом.

Правила:
1. Проверь перед записью: перед looma_deploy, looma_promote, looma_rollback,
   looma_stop и looma_secrets_set вызови looma_status и пойми, что сейчас
   запущено и на каком релизе.
2. Проверь после записи: после looma_deploy открой staging через looma_check,
   после looma_promote и looma_rollback открой prod. Не отвечает или ошибка:
   сначала looma_logs нужного процесса и окружения, потом выводы.
3. На prod переводи, только когда staging проверен или пользователь просит
   явно. looma_destroy только по прямой просьбе пользователя: это необратимо,
   база и бакет уходят вместе с сервисом.
4. Значения секретов не пересказывай и не пиши в файлы проекта: только
   looma_secrets_set. Процессы видят новые секреты после перезапуска.
5. Релиз не собрался: причина в log_tail результата looma_deploy; поправь
   проект и деплой снова. Модели и рецепты сервис зовёт только те, что объявлены
   в gpu: манифеста looma.yaml (иначе 403).
6. Запустить у себя до деплоя можно командой `looma dev` в терминале
   пользователя: окружение как на площадке, база и бакет в Docker, секреты в
   .env проекта.
7. Перенос чужого проекта на площадку идёт по skill looma-port: looma_assess
   (что мешает), план пользователю, looma_port init (Looma-версия проекта в
   .looma/project, исходник не меняется), правки в ней, looma_validate
   (манифест без релиза), looma_deploy, looma_check, отчёт. Модели для gpu:
   бери из looma_models.
8. С нового проекта или вопроса автора начинай по skill looma: что перед тобой
   (сервис, рецепт, модель, сборка, движок), какие возможности площадки ему
   подходят, по какому пути идти.
9. Свой код на видеокарте (движок): looma_engine_try ставит папку на свои узлы
   автора без ревью; проверка: looma_model_add на этом движке, затем
   looma_call. В сеть и другим авторам только после ревью (looma_engine_submit
   с папкой движка, по просьбе пользователя; GitHub не нужен, но можно).
10. Узлы: looma_node_connect даёт команду с ключом. Ключ не пересказывай; команду
   запускает пользователь на машине с видеокартой (или ты, если он попросил и
   это его машина). Делиться узлом с сетью и выбирать принимаемый код может
   только сам владелец в кабинете.
"""


def _app_prop():
    return {"type": "string", "description": "имя сервиса (как в looma.yaml) или его id"}


ENV = {"type": "string", "enum": ["prod", "staging"], "description": "окружение"}

TOOLS = [
    {"name": "looma_whoami", "description": "Кто я: учётная запись, проект, права ключа.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "looma_apps", "description": "Мои сервисы с релизами окружений и адресами.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "looma_status",
     "description": "Состояние сервиса: окружения (релиз, состояние, адрес), процессы, "
                    "сертификат, последние переключения. Вызывать перед любым изменением.",
     "inputSchema": {"type": "object", "properties": {"app": _app_prop()}, "required": ["app"]}},
    {"name": "looma_init",
     "description": "Создать проект сервиса из шаблона в папке на диске.",
     "inputSchema": {"type": "object", "properties": {
         "directory": {"type": "string", "description": "папка проекта (будет создана)"},
         "template": {"type": "string", "description": "шаблон",
                      "enum": list(ops.SHOWN_TEMPLATES)},
         "name": {"type": "string", "description": "имя сервиса (латиница, цифры, дефис)"}},
         "required": ["directory"]}},
    {"name": "looma_assess",
     "description": "Оценить проект в папке: подойдёт ли площадке, что мешает (блокеры), что "
                    "переделать, с местами файл:строка; черновик looma.yaml. Ключ не нужен.",
     "inputSchema": {"type": "object", "properties": {
         "directory": {"type": "string", "description": "папка проекта"}},
         "required": ["directory"]}},
    {"name": "looma_port",
     "description": "Looma-версия проекта в .looma/project рядом с исходником автора: исходник "
                    "не меняется. init: скопировать проект туда (своя история git, ветка "
                    "original хранит исходник как был); правки переноса, looma_validate, "
                    "looma_deploy и отчёт делаются в этой папке. status: что поменял перенос "
                    "и что изменилось в исходнике с тех пор. sync: принести новые правки "
                    "исходника в Looma-версию слиянием (конфликты назовёт).",
     "inputSchema": {"type": "object", "properties": {
         "directory": {"type": "string",
                       "description": "папка исходного проекта или его .looma/project"},
         "action": {"type": "string", "enum": ["init", "status", "sync"], "default": "status"}},
         "required": ["directory"]}},
    {"name": "looma_validate",
     "description": "Проверить looma.yaml и проект без релиза: все ошибки манифеста сразу, "
                    "модели из gpu: (есть ли в каталоге, спят ли), иконка, Dockerfile, архив. "
                    "Секунды вместо релиза.",
     "inputSchema": {"type": "object", "properties": {
         "directory": {"type": "string", "description": "папка с looma.yaml"}},
         "required": ["directory"]}},
    {"name": "looma_models",
     "description": "Модели каталога: имя для gpu: манифеста, тип (text, image, video, "
                    "embedding, rerank), отвечает или спит, контекст, цена в копейках (за 1M "
                    "токенов, изображение или секунду видео): по ней считается себестоимость. "
                    "Имя модели это адрес её весов (Qwen/Qwen3-8B); в aliases прежние имена, "
                    "они тоже работают; в weights адрес весов. С query ищет модель по имени, "
                    "прежнему имени или адресу весов: одни веса дают одну модель, поэтому сначала "
                    "ищи, потом заводи (looma_model_add). В builds сборки модели (движок с "
                    "расширениями): обычный вызов идёт на свободную реплику любой из них.",
     "inputSchema": {"type": "object", "properties": {
         "query": {"type": "string", "description": "имя или адрес весов HuggingFace"}}}},
    {"name": "looma_hf",
     "description": "Аккаунты HuggingFace автора. Модели на весах подтверждённого аккаунта "
                    "(свой и организации, где он администратор) считаются его моделями: цена, доход, "
                    "автор в паспорте; имя модели не меняется. list: подтверждённые; login: "
                    "адрес подтверждения, его открывает человек в браузере, войдя в кабинет "
                    "(вход через HuggingFace); forget: снять подтверждение (модели вернутся "
                    "площадке). Предлагай, когда автор говорит, что веса на HuggingFace его, или "
                    "его имя автора совпало с аккаунтом HuggingFace; не предлагай для чужих "
                    "открытых весов.",
     "inputSchema": {"type": "object", "properties": {
         "action": {"type": "string", "enum": ["list", "login", "forget"]},
         "name": {"type": "string", "description": "forget: аккаунт или организация"}}}},
    {"name": "looma_build",
     "description": "Сборки: движок конкретной версии с расширениями, автор, описание, карты, "
                    "на которых работает. Модель это веса и сборка, у одной модели может быть "
                    "несколько сборок (FreeToken на V100, vLLM на 4090 и A30): обычный вызов "
                    "идёт на любую. Закреплять сборку (build в looma_call, build в шаге gpu: "
                    "манифеста, build у рецепта-настройки) предлагай, только когда сервису "
                    "нужно поведение именно этой сборки (формат вывода, своё расширение, "
                    "воспроизводимость); закрепление может стоить надбавку её автора. Не "
                    "закрепляй ради скорости или цены: это решает площадка. Закреплённый вызов "
                    "идёт только на присоединённую сборку: чужую до присоединения проверь "
                    "своей сборкой на своих узлах (attach с own=true и name, вызов "
                    "автор/имя). list: сборки (с model: "
                    "сборки модели); show: подробно; add: своя сборка из движка (engine) и "
                    "открытых расширений (extensions), движок без расширений уже сборка; set: "
                    "summary, cards, surcharge (копейки по единицам: price_in, price_out, "
                    "price_image, price_second, price_call; {} убирает) своей сборки или движка; "
                    "attach: присоединить сборку к модели (own=true и name: своя сборка на своих "
                    "узлах, отвечает только автору), только по слову автора; повторное "
                    "отвечает имеющейся строкой; detach: отцепить (владелец модели; от модели "
                    "площадки тот, кто присоединил, и администратор). Аргументы: list (model), show и set (ref), add (ref, "
                    "engine, extensions, summary, cards, surcharge), attach (model, build, "
                    "own, name), detach (model, build).",
     "inputSchema": {"type": "object", "properties": {
         "action": {"type": "string",
                    "enum": ["list", "show", "add", "set", "attach", "detach"]},
         "ref": {"type": "string", "description": "show, set: автор/сборка; add: имя сборки"},
         "model": {"type": "string", "description": "list, attach, detach: модель"},
         "build": {"type": "string", "description": "attach, detach: сборка"},
         "engine": {"type": "string", "description": "add: движок (looma/comfyui, "
                                                     "автор/движок)"},
         "extensions": {"type": "array", "items": {"type": "string"},
                        "description": "add: расширения автор/набор[@N]"},
         "summary": {"type": "string"}, "cards": {"type": "string"},
         "surcharge": {"type": "object", "description": "add, set: надбавка за закрепление, "
                                                        "копейки"},
         "own": {"type": "boolean", "description": "attach: своя сборка на своих узлах"},
         "name": {"type": "string", "description": "attach с own: имя своей сборки"}}}},
    {"name": "looma_model_list",
     "description": "Свои модели автора в каталоге (не модели сети: те в looma_models): имя "
                    "(адрес весов или `автор/имя`), вид (веса, адаптер), состояние, публикация, "
                    "цена в копейках. handle: имя автора.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "looma_model_check",
     "description": "Проверить веса с HuggingFace без запуска: формат safetensors, размер, нет "
                    "ли своего кода модели, встанет ли модель в сети сейчас. С comfy (описание "
                    "графа ComfyUI) проверяет граф, входы, выход, веса, память и род вызова; сам граф "
                    "потом заводят рецептом (looma_recipe add с graph). С движком автора "
                    "(engine вида автор/движок) repo нужен, только если движок работает с "
                    "весами: тогда проверяется, есть ли узлы, на которых движок встанет.",
     "inputSchema": {"type": "object", "properties": {
         "repo": {"type": "string", "description": "репозиторий: владелец/модель"},
         "weights": {"type": "string", "description": "запись весов вместо repo: автор/веса, "
                                                      "можно с @версией (looma_weights)"},
         "engine": {"type": "string", "description": "движок; по умолчанию torch"},
         "comfy": {"type": "string", "description": "граф ComfyUI: путь к "
                                                    "описанию *.comfy.yaml (graph, output, "
                                                    "inputs, weights); черновик даёт "
                                                    "looma_comfy_inspect"},
         "recipe": {"type": "object", "description": "параметры движка, если нужны"}}}},
    {"name": "looma_model_add",
     "description": "Добавить модель в каталог. Одни веса дают одну модель: сначала "
                    "looma_models с query (адрес весов); если модель есть, отказ 409 "
                    "model_exists назовёт её, зови её. Веса HuggingFace (repo или weights): имя "
                    "модели будет адресом весов, name не нужен. Чужие открытые веса дают модель площадки "
                    "(её видят и зовут все, цену ставит площадка, денег и управления у "
                    "заведшего нет; always к ней не применяется); свои веса подтверждённого "
                    "аккаунта (looma_hf) дают свою модель автора. Копию чужих файлов под другим "
                    "адресом площадка не примет. С own_nodes и name выйдет модель только на своих узлах и "
                    "только для автора, хоть на чужих весах (зовётся автор/имя). Остальное как "
                    "раньше: base и adapter (модель каталога с "
                    "адаптером LoRA, свои реплики). Граф ComfyUI не модель, а рецепт: "
                    "looma_recipe add с graph (описание *.comfy.yaml), его зовут по имени, "
                    "считают общие реплики ComfyUI площадки, цена за вызов; на наборах узлов вне "
                    "общей сборки или на своих узлах нужен рецепт со сборкой (build, own); модель-граф "
                    "площадка не заведёт, отказ подскажет рецепт. Системный промпт, шаблон и поля "
                    "входа поверх "
                    "модели каталога это тоже рецепт: looma_recipe add с base и preset. Сначала "
                    "модель видит только "
                    "автор. handle нужен один раз, если имя автора ещё не задано.",
     "inputSchema": {"type": "object", "properties": {
         "name": {"type": "string", "description": "имя модели: латиница, цифры, точка, дефис"},
         "repo": {"type": "string"},
         "weights": {"type": "string", "description": "запись весов: автор/веса[@версия]"},
         "from_recipe": {"type": "string", "description": "свой рецепт полей движка "
                                                          "(looma_recipe): "
                                                          "автор/рецепт[@версия]"},
         "engine": {"type": "string"},
         "comfy": {"type": "string", "description": "не нужен: граф ComfyUI заводят "
                                                    "рецептом (looma_recipe add с graph), "
                                                    "площадка модель-граф не заведёт"},
         "recipe": {"type": "object", "description": "параметры движка"},
         "base": {"type": "string", "description": "модель каталога из looma_models"},
         "adapter": {"type": "string", "description": "адаптер LoRA: имя или номер"},
         "summary": {"type": "string", "description": "одна строка о модели"},
         "always": {"type": "boolean", "description": "держать реплику всегда"},
         "own_nodes": {"type": "boolean", "description": "держать модель только на своих узлах "
                                                         "автора (раздел «Узлы» кабинета)"},
         "node": {"type": "string", "description": "модель на движке автора: только на этом "
                                                   "своём узле (looma_node_list)"},
         "handle": {"type": "string", "description": "имя автора, если ещё не задано"}}}},
    {"name": "looma_engine_list",
     "description": "Прежний список своих движков и расширений; уйдёт в следующем выпуске "
                    "kit. Вместо него looma_build с action list: сборки и свой код на ревью "
                    "одним списком.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "looma_engine_submit",
     "description": "Подать версию своего движка или расширения на ревью площадки. Основной "
                    "путь, как у сервиса: папка движка из рабочей среды (directory) с "
                    "looma-engine.yaml (или looma-extension.yaml) и пакетом на Python "
                    "упаковывается и уходит на ревью. По желанию вместо папки можно дать открытый "
                    "репозиторий на GitHub и коммит (repo, commit, path). Версия ждёт "
                    "проверки; новая версия проходит ревью заново. Только по прямой просьбе "
                    "пользователя.",
     "inputSchema": {"type": "object", "properties": {
         "directory": {"type": "string", "description": "папка движка (основной путь)"},
         "origin": {"type": "string", "description": "с папкой: ссылка https:// на код, если "
                                                     "он где-то опубликован (не проверяется)"},
         "repo": {"type": "string", "description": "по желанию вместо папки: "
                                                   "https://github.com/автор/репозиторий"},
         "commit": {"type": "string", "description": "с repo: коммит целиком, 40 знаков"},
         "path": {"type": "string", "description": "с repo: папка с манифестом, если он не "
                                                   "в корне"},
         "extension": {"type": "boolean", "description": "с repo: это расширение движка (у "
                                                         "папки вид берётся из манифеста)"},
         "fee": {"type": "object", "description": "доля автора движка с чужих вызовов, "
                                                  "копейки: {price_call} за вызов модели со "
                                                  "своим API, {price_in, price_out} за 1M "
                                                  "токенов у модели чата"},
         "own": {"type": "boolean", "description": "версия без ревью, только на свои узлы "
                                                   "(как looma_engine_try)"}}}},
    {"name": "looma_engine_code",
     "description": "Код одобренной версии любого движка автора: откуда собран, команда "
                    "запуска, зависимости, файлы; с file: один файл текстом. Его видит любой, "
                    "кто вошёл. Нужен, например, владельцу узла, который решает, какие движки "
                    "авторов принимать, или автору, который строит модель на чужом движке.",
     "inputSchema": {"type": "object", "properties": {
         "engine": {"type": "string", "description": "автор/движок"},
         "file": {"type": "string", "description": "путь файла в версии"},
         "number": {"type": "integer", "description": "номер версии; без него последняя "
                                                      "одобренная"}},
         "required": ["engine"]}},
    {"name": "looma_engine_try",
     "description": "Поставить свой движок или расширение из папки на свои узлы автора, без "
                    "ревью и без GitHub: папка с looma-engine.yaml (или looma-extension.yaml) "
                    "упаковывается и становится новой версией, одобренной сразу. Такая версия "
                    "работает только на узлах этой учётной записи и не видна другим авторам. "
                    "Дальше looma_model_add с engine `автор/движок` (или looma_model_set с "
                    "engine_version), затем looma_call. Для сети и других авторов нужен "
                    "looma_engine_submit.",
     "inputSchema": {"type": "object", "properties": {
         "directory": {"type": "string", "description": "папка движка"}},
         "required": ["directory"]}},
    {"name": "looma_node_list",
     "description": "Свои узлы автора: на связи ли, видеокарта и свободная память, версия "
                    "агента, делится ли узел с сетью, что на нём работает, какие движки на него "
                    "встанут и почему нет, начислено за месяц.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "looma_node_connect",
     "description": "Подключить новую свою машину с видеокартой: ключ и команда docker run. "
                    "Нужны драйвер NVIDIA, Docker и NVIDIA Container Toolkit. В команде ключ: он "
                    "показывается один раз, не пересказывай его в ответах. Узел работает "
                    "только на автора; делиться им с сетью автор решает в кабинете.",
     "inputSchema": {"type": "object", "properties": {
         "label": {"type": "string", "description": "подпись узла, например «домашний ПК»"}}}},
    {"name": "looma_node_rename",
     "description": "Поменять подпись своего узла.",
     "inputSchema": {"type": "object", "properties": {
         "node": {"type": "string", "description": "узел: имя или подпись"},
         "title": {"type": "string"}}, "required": ["node", "title"]}},
    {"name": "looma_node_disconnect",
     "description": "Отключить свой узел: ключ отзывается, работа на машине снимается. Только по "
                    "прямой просьбе пользователя; confirm повторяет имя узла.",
     "inputSchema": {"type": "object", "properties": {
         "node": {"type": "string"}, "confirm": {"type": "string"}},
         "required": ["node", "confirm"]}},
    {"name": "looma_call",
     "description": "Пробный вызов модели или рецепта ключом автора: проверить свою модель, "
                    "рецепт или движок. Чат: text. Изображение: image_prompt (файл пишется в "
                    "out). Рецепт со своим входом: input (поля по именам). Черновик рецепта "
                    "`автор/рецепт@N` (или @черновик, это свежая версия) зовёт только автор: "
                    "настройка отвечает как модель, черновик полей движка или графа ComfyUI "
                    "считается заданием (input: входы, files: имя → путь к файлу, out: "
                    "файл или папка). Модель со своим API (`автор/модель`): path, method, "
                    "body, headers; async=true: долгое вычисление заданием, ответом придёт номер "
                    "задания для looma_job (у изображения и видео тоже). Ответ службы с двоичным "
                    "телом пишется в out. build закрепляет присоединённую сборку модели "
                    "(looma/vllm, автор/сборка): ответит только она. Чужую сборку до "
                    "присоединения проверяют своей сборкой на своих узлах (looma_build attach "
                    "с own=true).",
     "inputSchema": {"type": "object", "properties": {
         "model": {"type": "string"}, "text": {"type": "string"},
         "image_prompt": {"type": "string"},
         "input": {"type": "object", "description": "поля входа рецепта или входы черновика "
                                                    "полей движка"},
         "files": {"type": "object", "description": "черновик полей или графа: имя файла для "
                                                    "движка или графа → путь"},
         "images": {"type": "array", "items": {"type": "string"},
                    "description": "с image_prompt: исходные изображения для правки (пути к "
                                   "файлам или ссылки)"},
         "path": {"type": "string", "description": "путь у службы со строкой запроса"},
         "method": {"type": "string", "description": "по умолчанию POST"},
         "body": {"description": "тело: объект уходит JSON, строка уходит текстом"},
         "headers": {"type": "object"},
         "async": {"type": "boolean", "description": "долгое вычисление заданием"},
         "build": {"type": "string", "description": "закрепить сборку модели"},
         "out": {"type": "string", "description": "файл для изображения или двоичного ответа"}},
         "required": ["model"]}},
    {"name": "looma_job",
     "description": "Задание (run_…, image_…, video_… или вызов черновика cmp_…): состояние, ход в процентах, результат. wait=true: "
                    "дождаться (до timeout_s), out: сохранить результат в файл или в папку "
                    "(файл ляжет туда под номером задания), cancel: снять.",
     "inputSchema": {"type": "object", "properties": {
         "id": {"type": "string"}, "wait": {"type": "boolean"},
         "timeout_s": {"type": "number"}, "out": {"type": "string"},
         "cancel": {"type": "boolean"}}, "required": ["id"]}},
    {"name": "looma_income",
     "description": "Доход автора за период (week, month, all): сервисы, свои модели, движки "
                    "(доли с чужих вызовов), узлы, отданные сети. Выплат пока нет: это учёт.",
     "inputSchema": {"type": "object", "properties": {
         "period": {"type": "string", "enum": ["week", "month", "all"]}}}},
    {"name": "looma_engine_share",
     "description": "Открыть свой одобренный движок или расширение другим авторам (public: "
                    "true) или закрыть (false). Только по прямой просьбе пользователя.",
     "inputSchema": {"type": "object", "properties": {
         "name": {"type": "string"}, "public": {"type": "boolean"}},
         "required": ["name", "public"]}},
    {"name": "looma_model_set",
     "description": "Поменять свою модель: summary; price в копейках (price_call за вызов "
                    "модели со своим API, {price_in, price_out} за "
                    "1M токенов, price_image, price_second; {} убирает цену); "
                    "always (держать реплику всегда или разрешить засыпать); engine_version "
                    "(перевести модель на другую версию движка автора: имя, цена и публикация "
                    "остаются, реплики заменяются сами).",
     "inputSchema": {"type": "object", "properties": {
         "name": {"type": "string"}, "summary": {"type": "string"},
         "price": {"type": "object"},
         "always": {"type": "boolean"},
         "own_nodes": {"type": "boolean", "description": "true: только свои узлы, false: "
                                                         "ещё и узлы сети"},
         "engine_version": {"description": "номер одобренной версии движка автора или "
                                           "\"latest\""},
         "weights_version": {"description": "версия записи весов: номер закрепляет модель на "
                                            "ней, \"latest\" переводит на свежую (на новый "
                                            "коммит модель сама не переходит; вышедшую версию "
                                            "показывает weights_update в looma_model_list)"},
         "fields": {"type": "object", "description": "поля движка: имя и значение; null "
                                                     "убирает поле"},
         "node": {"type": "string", "description": "свой узел для модели на движке автора; "
                                                   "пустая строка убирает выбор"}},
         "required": ["name"]}},
    {"name": "looma_comfy_sets",
     "description": "Наборы узлов ComfyUI, которые граф может назвать в extensions: одобренные "
                    "расширения движка comfyui (свои и открытые) с узлами, папками весов и "
                    "форматами весов. Если узла нет ни в ядре, ни в наборах, набор подают на ревью "
                    "расширением (looma-extension.yaml с extends: comfyui).",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "looma_comfy_inspect",
     "description": "Разобрать граф ComfyUI без запуска: какие узлы из ядра, какие дают наборы "
                    "узлов площадки (их ставит в extensions черновика), каких нет нигде; "
                    "узел-выход, файлы весов из загрузчиков, поля, похожие на входы графа, род "
                    "вызова и что поправить. С write записывает черновик описания *.comfy.yaml "
                    "(файлы своих записей весов и общего списка названы записью, entry; "
                    "остальным repo дописывает автор, файл закрепится коммитом HuggingFace). "
                    "Описание с выходом и входами кладут в рецепт (looma_recipe add с graph): "
                    "тогда граф зовут по имени. Граф удачного вызова черновика берётся по "
                    "номеру cmp_….",
     "inputSchema": {"type": "object", "properties": {
         "graph": {"type": "string", "description": "путь к графу в API-формате "
                                                    "(Workflow → Export (API)), номер задания cmp_… или "
                                                    "рецепт-граф автор/рецепт (граф с площадки; с write он "
                                                    "ляжет рядом с черновиком)"},
         "write": {"type": "string", "description": "куда записать черновик описания; файл "
                                                    "не перезаписывается"}},
         "required": ["graph"]}},
    {"name": "looma_comfy_run",
     "description": "Прежняя команда для графа, уйдёт в следующем выпуске kit: не предлагай, вместо "
                    "него looma_recipe с action try (граф ложится версией рецепта и зовётся "
                    "черновиком). Пока работает обёрткой: граф ложится рабочим рецептом "
                    "автор/run-comfyui. Граф: API-формат или описание *.comfy.yaml (тогда веса из "
                    "него); без весов загрузчики берут файлы своих записей весов и общего "
                    "списка (looma_comfy_weights). Узлы: ядро и открытые наборы "
                    "(looma_comfy_sets), наборы называть не нужно. Входные файлы, которые граф "
                    "грузит по имени (LoadImage), лежащие рядом с графом, едут сами. Ключом "
                    "автора бесплатно; у автора одно вычисление идёт и до пяти ждут, счёт "
                    "графа до 10 минут (и до 30 минут закачки весов).",
     "inputSchema": {"type": "object", "properties": {
         "graph": {"type": "string", "description": "путь к графу в API-формате или к описанию "
                                                    "*.comfy.yaml"},
         "weights": {"type": "string", "description": "с графом JSON: путь к описанию "
                                                      "*.comfy.yaml, из которого взять веса"},
         "files": {"type": "object", "description": "входные файлы: имя в графе → путь"},
         "out": {"type": "string", "description": "куда сохранить файлы"},
         "wait": {"type": "boolean", "description": "ждать конца (по умолчанию да)"}},
         "required": ["graph"]}},
    {"name": "looma_comfy_editor",
     "description": "Открыть редактор ComfyUI площадки в браузере человека: настоящий интерфейс "
                    "ComfyUI без своей видеокарты, инструмент Looma на витрине. Вход учётной "
                    "записью витрины; в первый раз редактор попросит разрешить ему доступ к "
                    "каталогу человека (рецепты, веса и модели, вызовы черновиков рецептов, публикация). "
                    "«Запустить» кладёт граф версией рецепта вкладки и бесплатно зовёт её "
                    "черновиком, «Сохранить» даёт рецепт-граф, "
                    "меню Looma Float: «Опубликовать» (граф зовут по имени автор/граф, цена за "
                    "вызов, после проверки площадки его зовут все) и «Открыть авторам» (граф смотрят "
                    "целиком и копируют). Предлагай "
                    "человеку, который собирает граф мышью и у которого нет видеокарты; если граф "
                    "уже файлом у тебя, зови его черновиком: looma_recipe с action try. Сам ты в "
                    "браузер не ходишь: сохранённые графы видны в looma_recipe, вызовы "
                    "черновиков в looma_comfy_runs.",
     "inputSchema": {"type": "object", "properties": {
         "open": {"type": "boolean", "description": "открыть в браузере (по умолчанию да); "
                                                    "false: только адрес"}}}},
    {"name": "looma_comfy_runs",
     "description": "Свои вызовы черновиков графов ComfyUI (из looma_recipe try, looma_call, "
                    "редактора): состояние, версия рецепта, ход по узлам, файлы по узлам, "
                    "ошибка. С id показывает один вызов, с cancel снимает его.",
     "inputSchema": {"type": "object", "properties": {
         "id": {"type": "string", "description": "номер задания cmp_…"},
         "cancel": {"type": "boolean", "description": "снять вызов id"}}}},
    {"name": "looma_weights",
     "description": "Записи весов каталога. Репозиторий HuggingFace целиком это одна общая "
                    "запись по адресу (Qwen/Qwen3-8B): площадки или автора, подтвердившего "
                    "аккаунт; повторный add закрепляет свежий коммит (новая версия; модели на неё "
                    "переводит их владелец, у моделей площадки администратор: looma_model_set с "
                    "weights_version), existed и model в ответе говорят, что запись и модель "
                    "уже есть; копию тех же файлов под другим адресом площадка не примет. Отдельные файлы "
                    "safetensors или GGUF (веса графов ComfyUI) ложатся своими записями автор/веса, "
                    "сначала закрытыми. list: свои, открытые и свои адаптеры; add; show: с "
                    "версиями; open, close: отдельные файлы другим авторам; remove: убрать свою "
                    "(модели работают дальше). Веса проверяются как у своих моделей: открытый "
                    "репозиторий без соглашения, safetensors, без своего кода модели.",
     "inputSchema": {"type": "object", "properties": {
         "action": {"type": "string", "enum": ["list", "add", "show", "open", "close", "remove"],
                    "description": "list (по умолчанию), add, show, open, close, remove"},
         "ref": {"type": "string", "description": "add: владелец/репозиторий целиком или "
                                                  "владелец/репозиторий/путь/файл.safetensors; "
                                                  "остальные: автор/веса или имя своей записи"},
         "name": {"type": "string", "description": "add: имя записи; по умолчанию по "
                                                   "репозиторию"},
         "summary": {"type": "string", "description": "add: одна строка о весах"},
         "revision": {"type": "string", "description": "add: коммит, ветка или метка; без "
                                                       "него последний"},
         "folder": {"type": "string", "description": "add с файлом: папка файла в раскладке "
                                                     "ComfyUI"},
         "open": {"type": "boolean", "description": "add: сразу открыть другим авторам"}}}},
    {"name": "looma_run",
     "description": "Прежняя команда (рецепт в запросе), уйдёт в следующем выпуске kit: вместо "
                    "неё свой рецепт "
                    "(looma_recipe add или try) и вызов черновика (looma_call с "
                    "`автор/рецепт@N`). Рецепт в запросе ложится черновиком рабочего рецепта "
                    "`автор/run-<движок>`. "
                    "Рецепт в теле вызова движку. Движки: "
                    "автора с runs: true (recipe: поля движка, проверяются той же схемой, что "
                    "у модели, или recipe_ref: запись рецепта полей; inputs: входы) и "
                    "looma/comfyui площадки (graph: путь к графу в API-формате или к "
                    "описанию *.comfy.yaml, weights: описание с весами, или recipe_ref: "
                    "рецепт-граф; входные файлы рядом с графом едут сами, файлы результата "
                    "ложатся в out). Ждёт ответ, wait=false даёт номер cmp_…; без engine "
                    "показывает свои вызовы. На движке автора время карты и доля автора движка "
                    "записываются вызывающему; граф ComfyUI ключом автора бесплатный. "
                    "Не предлагай: рецепт или граф до модели проверяет looma_recipe с action "
                    "try, для постоянных вызовов из сервиса модель (looma_model_add) или "
                    "опубликованный рецепт в gpu: looma.yaml.",
     "inputSchema": {"type": "object", "properties": {
         "engine": {"type": "string", "description": "движок: автор/движок или looma/comfyui"},
         "recipe": {"type": "object", "description": "поля движка автора"},
         "recipe_ref": {"type": "string", "description": "запись рецепта полей или рецепт-граф "
                                                         "вместо recipe и graph"},
         "graph": {"type": "string", "description": "looma/comfyui: путь к графу в API-формате "
                                                    "или к описанию *.comfy.yaml"},
         "weights": {"type": "string", "description": "looma/comfyui с графом JSON: путь к "
                                                      "описанию *.comfy.yaml с весами"},
         "inputs": {"type": "object", "description": "входы вызова движка автора"},
         "files": {"type": "object", "description": "файлы для движка: имя → путь к файлу; "
                                                    "служба получит ссылки на них (у ComfyUI "
                                                    "имя такое, как граф называет файл)"},
         "out": {"type": "string", "description": "looma/comfyui: папка для файлов результата"},
         "wait": {"type": "boolean", "description": "ждать ответ (по умолчанию да)"}}}},
    {"name": "looma_recipe",
     "description": "Рецепты: задача поверх модели, с версиями. Вид preset: настройка "
                    "(base и preset: system, template, inputs, params у текста; prompt, inputs, "
                    "params у изображений и видео). Его зовут по имени автор/рецепт, как модель "
                    "(looma_call, gpu: в looma.yaml), своих реплик у него нет; у него надбавка к "
                    "цене модели (price) и публикация. Вид graph: граф ComfyUI (graph: путь к "
                    "описанию *.comfy.yaml с выходом и входами или к графу в API-формате; "
                    "«Сохранить» в редакторе ComfyUI тоже пишет такой рецепт). Граф с выходом "
                    "тоже зовут по имени (/v1/images, /v1/videos или свой API /v1/run/автор/граф, "
                    "gpu: в looma.yaml): своих реплик нет, считают общие реплики ComfyUI "
                    "площадки там, где веса уже загружены; цена за вызов (price_call), время карты "
                    "автору в расходы, за простой он не платит. Граф на наборах узлов вне общей "
                    "сборки (свой без ревью, закрытый, прежняя версия) закрепляют за сборкой "
                    "ComfyUI с ними (build: автор/сборка из looma_build add с engine "
                    "looma/comfyui), на своих узлах ставят own с build (без наборов build "
                    "looma/comfyui). Вид fields: поля движка автора "
                    "(engine и fields), его публикуют моделью из рецепта. Каждая правка даёт версию; "
                    "каждую версию автор зовёт черновиком `автор/рецепт@N` (свежую: "
                    "@черновик): так рецепт пробуют до публикации. "
                    "list: "
                    "свои и открытые рецепты других авторов; show: с версиями, содержимым и "
                    "вызовом (call: имя, цена, публикация, какая версия отвечает, kind: что "
                    "отдаёт вызов); add: завести или новая версия своего (с price сразу цена); "
                    "set: price ({} без надбавки, у графа бесплатно) и summary; copy: копия "
                    "открытого рецепта у себя (пометка «основано на»); model: модель из рецепта "
                    "полей (в name имя модели); publish: опубликовать настройку или граф, после "
                    "проверки площадки "
                    "его зовут все, содержимое скрыто; у опубликованного на проверку уходит "
                    "свежая версия; unpublish: снять с публикации; open: открыть авторам, "
                    "рецепт увидят целиком и смогут копировать; close: закрыть для авторов; "
                    "remove: убрать (по имени он больше не отвечает). publish и open только по "
                    "слову автора. Чужой рецепт копируют, чтобы править.",
     "inputSchema": {"type": "object", "properties": {
         "action": {"type": "string", "enum": ["list", "show", "add", "try", "set", "copy",
                                               "model", "publish", "unpublish", "open", "close",
                                               "remove"],
                    "description": "list (по умолчанию), show, add (сохранить: по имени "
                                   "отвечает последняя сохранённая версия), try (проба: версия "
                                   "и сразу вызов черновика, ответ по имени не меняет; без base, "
                                   "engine, graph зовёт свежую версию ref), set, copy, model, "
                                   "publish, unpublish, open, close, remove"},
         "ref": {"type": "string", "description": "автор/рецепт или имя своего рецепта"},
         "name": {"type": "string", "description": "add: имя рецепта; copy: имя копии; model: "
                                                   "имя модели"},
         "base": {"type": "string", "description": "add: модель каталога под настройку"},
         "build": {"type": "string", "description": "add с base: закрепить сборку модели под "
                                                     "настройкой, только когда нужно её "
                                                     "поведение; add графа: сборка ComfyUI с "
                                                     "наборами узлов вне общей сборки"},
         "own": {"type": "boolean", "description": "add графа с build: считать на своих узлах "
                                                   "автора (и вызовы других тоже)"},
         "preset": {"type": "object", "description": "add: настройка"},
         "engine": {"type": "string", "description": "add: движок автора, автор/движок"},
         "fields": {"type": "object", "description": "add: поля движка"},
         "summary": {"type": "string", "description": "add, set, model: одна строка"},
         "text": {"type": "string", "description": "try у настройки: сообщение или промпт"},
         "input": {"type": "object", "description": "try: поля входа настройки или входы "
                                                    "движка"},
         "files": {"type": "object", "description": "try у полей движка или графа: имя файла "
                                                    "→ путь"},
         "out": {"type": "string", "description": "try: файл или папка для ответа"},
         "force": {"type": "boolean", "description": "remove: убрать и опубликованный рецепт "
                                                     "(его зовут клиенты); только по слову "
                                                     "автора, иначе сначала unpublish"},
         "price": {"type": "object", "description": "add, set: у настройки надбавка к "
                                                    "цене модели в копейках ({price_in, "
                                                    "price_out} за 1M токенов, price_image, "
                                                    "price_second); у графа ComfyUI цена за "
                                                    "вызов {price_call}; {} без цены"},
         "weights": {"type": "string", "description": "model из рецепта полей: запись весов"},
         "repo": {"type": "string", "description": "model из рецепта полей: репозиторий"},
         "graph": {"type": "string", "description": "add графа ComfyUI: путь к графу в "
                                                    "API-формате или к описанию *.comfy.yaml"}}}},
    {"name": "looma_access",
     "description": "Доступы сервисов к каталогу человека: каким сервисам он разрешил "
                    "заводить неопубликованные записи весов, рецепты и модели от его имени (и, с правом "
                    "catalog.publish, отправлять их на публикацию). list: список с правами и "
                    "последним использованием; revoke: отозвать доступ по номеру, действует со "
                    "следующего запроса сервиса (только по слову человека). Разрешает человек "
                    "сам на странице витрины, отсюда разрешить нельзя.",
     "inputSchema": {"type": "object", "properties": {
         "action": {"type": "string", "enum": ["list", "revoke"],
                    "description": "list (по умолчанию) или revoke"},
         "id": {"type": "integer", "description": "revoke: номер доступа из списка"}}}},
    {"name": "looma_comfy_weights",
     "description": "Файлы графов ComfyUI: файлы своих записей весов с папкой ComfyUI и "
                    "общий список (записи площадки looma/…, открытые записи авторов, веса "
                    "опубликованных графов). Обёртка над записями весов; основное делает "
                    "looma_weights (add с folder). Из списков редактор заполняет загрузчики, "
                    "looma_comfy_run без весов берёт файлы, которые грузит граф, а черновик "
                    "looma_comfy_inspect называет их записью (entry). В графе файл называют "
                    "именем файла или владелец/репозиторий/файл, если имя не одно. add "
                    "заводит свою запись весов с этим файлом (закрепление по HuggingFace); "
                    "remove убирает запись, модели на ней работают.",
     "inputSchema": {"type": "object", "properties": {
         "action": {"type": "string", "enum": ["list", "add", "remove"],
                    "description": "list (по умолчанию), add или remove"},
         "ref": {"type": "string", "description": "add: владелец/репозиторий/путь на "
                                                  "HuggingFace; remove: запись автор/веса, "
                                                  "владелец/репозиторий/путь или имя файла"},
         "folder": {"type": "string", "description": "add: папка ComfyUI (checkpoints, "
                                                     "diffusion_models, loras, vae, "
                                                     "text_encoders…) или набора узлов"},
         "revision": {"type": "string", "description": "add: коммит; без него последний"}}}},
    {"name": "looma_model_logs",
     "description": "Хвост лога реплик своей модели (свежие три запуска): почему движок не "
                    "встал, упал или отвечает ошибкой. Состояние и ошибка задачи, текст вывода "
                    "службы. Смотреть после looma_model_add или looma_engine_try, если модель "
                    "не отвечает.",
     "inputSchema": {"type": "object", "properties": {
         "name": {"type": "string"}, "tail": {"type": "integer"}}, "required": ["name"]}},
    {"name": "looma_model_publish",
     "description": "Подать свою модель на публикацию: после проверки площадки её зовут все "
                    "авторы по её цене. Только по прямой просьбе пользователя.",
     "inputSchema": {"type": "object", "properties": {"name": {"type": "string"}},
                     "required": ["name"]}},
    {"name": "looma_model_unpublish",
     "description": "Снять свою модель с публикации или отозвать заявку: зовёт только автор.",
     "inputSchema": {"type": "object", "properties": {"name": {"type": "string"}},
                     "required": ["name"]}},
    {"name": "looma_model_delete",
     "description": "Удалить свою модель: реплики остановятся, сервисы, которые её зовут, "
                    "получат отказ. Необратимо; confirm должен повторять имя. Только по прямой "
                    "просьбе пользователя.",
     "inputSchema": {"type": "object", "properties": {
         "name": {"type": "string"}, "confirm": {"type": "string"}},
         "required": ["name", "confirm"]}},
    {"name": "looma_deploy",
     "description": "Собрать релиз из папки с looma.yaml и поставить на staging (с promote=true "
                    "и сразу на prod). Ждёт, пока релиз соберётся; при отказе отдаёт причину и хвост лога. "
                    "Минуты.",
     "inputSchema": {"type": "object", "properties": {
         "directory": {"type": "string", "description": "папка с looma.yaml"},
         "app": {"type": "string", "description": "имя, если не то, что в looma.yaml"},
         "promote": {"type": "boolean", "default": False}},
         "required": ["directory"]}},
    {"name": "looma_releases", "description": "Релизы сервиса: номер, статус, ошибка.",
     "inputSchema": {"type": "object", "properties": {"app": _app_prop()}, "required": ["app"]}},
    {"name": "looma_logs",
     "description": "Лог процесса: у идущего с узла, у упавшего сохранённый хвост.",
     "inputSchema": {"type": "object", "properties": {
         "app": _app_prop(), "process": {"type": "string", "description": "процесс (web, worker…)"},
         "environment": ENV, "tail": {"type": "integer", "default": 100}},
         "required": ["app"]}},
    {"name": "looma_check",
     "description": "Проверка после записи: запрос к вебу сервиса и код, время, начало "
                    "ответа. По умолчанию через API владельца: доходит до процесса и при "
                    "access: clients. public=true: по публичному адресу, как гость (шлюз, "
                    "сертификат, вход). Спящий веб просыпается этим запросом (до двух минут).",
     "inputSchema": {"type": "object", "properties": {
         "app": _app_prop(), "environment": ENV,
         "path": {"type": "string", "default": "/", "description": "путь на сайте сервиса"},
         "public": {"type": "boolean", "default": False}},
         "required": ["app"]}},
    {"name": "looma_promote", "description": "Перевести на prod релиз staging (или названный).",
     "inputSchema": {"type": "object", "properties": {
         "app": _app_prop(), "release": {"type": "integer"}}, "required": ["app"]}},
    {"name": "looma_rollback",
     "description": "Вернуть окружение (по умолчанию prod) на прошлый релиз.",
     "inputSchema": {"type": "object", "properties": {"app": _app_prop(), "environment": ENV},
                     "required": ["app"]}},
    {"name": "looma_stop", "description": "Остановить окружение (без environment оба).",
     "inputSchema": {"type": "object", "properties": {"app": _app_prop(), "environment": ENV},
                     "required": ["app"]}},
    {"name": "looma_restart",
     "description": "Перезапустить процесс (подхватит новые секреты); cron: запустить сейчас.",
     "inputSchema": {"type": "object", "properties": {
         "app": _app_prop(), "process": {"type": "string"}, "environment": ENV},
         "required": ["app", "process"]}},
    {"name": "looma_secrets_list", "description": "Имена секретов (значения не отдаются).",
     "inputSchema": {"type": "object", "properties": {"app": _app_prop()}, "required": ["app"]}},
    {"name": "looma_secrets_set",
     "description": "Поставить секреты {ИМЯ: значение}; null убирает.",
     "inputSchema": {"type": "object", "properties": {
         "app": _app_prop(),
         "values": {"type": "object", "additionalProperties": {"type": ["string", "null"]}}},
         "required": ["app", "values"]}},
    {"name": "looma_stats",
     "description": "Статистика сервиса за days дней: запросы по каналам, клиенты, события "
                    "charge, вызовы моделей и себестоимость по прайсу.",
     "inputSchema": {"type": "object", "properties": {
         "app": _app_prop(), "days": {"type": "integer", "default": 30}}, "required": ["app"]}},
    {"name": "looma_publish",
     "description": "Опубликовать страницу сервиса в маркетплейсе: берутся разделы listing "
                    "и events (цены) из looma.yaml релиза на prod, версия уходит на "
                    "модерацию. Только по просьбе пользователя: страницу сервиса увидят все.",
     "inputSchema": {"type": "object", "properties": {"app": _app_prop()}, "required": ["app"]}},
    {"name": "looma_listing",
     "description": "Страница сервиса на витрине: опубликована ли, что на модерации, причина отказа.",
     "inputSchema": {"type": "object", "properties": {"app": _app_prop()}, "required": ["app"]}},
    {"name": "looma_unpublish",
     "description": "Снять страницу сервиса с витрины (вернуть: looma_publish, снова через "
                    "модерацию). Только по просьбе пользователя.",
     "inputSchema": {"type": "object", "properties": {"app": _app_prop()}, "required": ["app"]}},
    {"name": "looma_destroy",
     "description": "Удалить сервис со всеми данными. Необратимо: только по прямой просьбе "
                    "пользователя; confirm: имя сервиса ещё раз.",
     "inputSchema": {"type": "object", "properties": {
         "app": _app_prop(), "confirm": {"type": "string"}}, "required": ["app", "confirm"]}},
]


class Server:
    def __init__(self, looma: Optional[Looma] = None, out=None) -> None:
        self._looma = looma
        self.out = out or sys.stdout
        self._progress_token = None
        self._progress_n = 0
        self.handlers: Dict[str, Callable] = {t["name"]: getattr(self, t["name"]) for t in TOOLS}

    @property
    def looma(self) -> Looma:
        if self._looma is None:
            self._looma = Looma()
            self._looma.key = config.user_key()
        if not self._looma.key:
            raise ops.OpError("нет ключа Looma Float: `looma login` в терминале или LOOMA_API_KEY")
        return self._looma

    # -------------------------------------------------------- протокол
    def send(self, message: dict) -> None:
        self.out.write(json.dumps(message, ensure_ascii=False) + "\n")
        self.out.flush()

    def handle(self, message: dict) -> Optional[dict]:
        method = message.get("method")
        ident = message.get("id")
        params = message.get("params") or {}
        if method == "initialize":
            wanted = params.get("protocolVersion")
            return self._ok(ident, {
                "protocolVersion": wanted if wanted in PROTOCOLS else PROTOCOLS[0],
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "looma", "version": __version__},
                "instructions": INSTRUCTIONS})
        if method == "ping":
            return self._ok(ident, {})
        if method == "tools/list":
            return self._ok(ident, {"tools": TOOLS})
        if method == "tools/call":
            return self._ok(ident, self.call(params.get("name"), params.get("arguments") or {},
                                             (params.get("_meta") or {}).get("progressToken")))
        if ident is None:              # уведомление (notifications/initialized и пр.)
            return None
        return {"jsonrpc": "2.0", "id": ident,
                "error": {"code": -32601, "message": f"метода {method!r} нет"}}

    @staticmethod
    def _ok(ident, result) -> dict:
        return {"jsonrpc": "2.0", "id": ident, "result": result}

    def call(self, name: str, arguments: dict, progress=None) -> dict:
        handler = self.handlers.get(name)
        if handler is None:
            return self._result(f"инструмента {name!r} нет", error=True)
        self._progress_token = progress
        self._progress_n = 0
        try:
            return self._result(handler(**arguments))
        except TypeError as exc:
            return self._result(f"неверные аргументы {name}: {exc}", error=True)
        except (LoomaError, ops.OpError, PackError) as exc:
            return self._result(getattr(exc, "message", None) or str(exc), error=True)
        except Exception as exc:      # агент должен увидеть причину, а не обрыв
            traceback.print_exc(file=sys.stderr)
            return self._result(f"{type(exc).__name__}: {exc}", error=True)

    @staticmethod
    def _result(value, error: bool = False) -> dict:
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False,
                                                                indent=2)
        return {"content": [{"type": "text", "text": text}], "isError": error}

    def _progress(self, text: str) -> None:
        print(text, file=sys.stderr, flush=True)
        if self._progress_token is not None:
            self._progress_n += 1
            self.send({"jsonrpc": "2.0", "method": "notifications/progress",
                       "params": {"progressToken": self._progress_token,
                                  "progress": self._progress_n, "message": text}})

    # -------------------------------------------------------- инструменты
    def looma_whoami(self):
        me = self.looma.whoami()
        return {k: me.get(k) for k in ("email", "role", "project_id", "project_role", "scopes")}

    def looma_apps(self):
        return [{k: a.get(k) for k in ("name", "id", "staging_release", "prod_release", "urls")}
                for a in self.looma.apps.list()]

    def looma_status(self, app: str):
        doc = self.looma.apps.get(app)
        return {"name": doc["name"], "id": doc["id"], "urls": doc.get("urls"),
                "tls": doc.get("tls"), "environments": doc.get("environments"),
                "recent_switches": (doc.get("deploys") or [])[:5],
                "releases": [{k: r.get(k) for k in ("number", "status", "error")}
                             for r in (doc.get("releases") or [])[:5]],
                "secrets": doc.get("secrets"), "models": (doc.get("token") or {}).get("models")}

    def looma_init(self, directory: str, template: str = "hello", name: Optional[str] = None):
        return ops.init(Path(directory), template, name)

    def looma_assess(self, directory: str):
        report = ops.assess(Path(directory))
        report.pop("markdown", None)
        return report

    def looma_port(self, directory: str, action: str = "status"):
        from loomafloat import port

        handlers = {"init": port.init, "status": port.status, "sync": port.sync}
        if action not in handlers:
            raise ops.OpError("action: init, status или sync")
        return handlers[action](Path(directory))

    def looma_validate(self, directory: str):
        looma = self._looma
        if looma is None:
            looma = Looma()
            looma.key = config.user_key()
        return ops.validate(looma if looma.key else None, Path(directory))

    def looma_models(self, query: str = ""):
        keep = ("id", "kind", "status", "context", "dimensions", "owned_by", "price_in",
                "price_out", "price_image", "price_second", "price_call", "aliases", "weights",
                "builds")
        rows = [{k: m.get(k) for k in keep if m.get(k) is not None}
                for m in self.looma.models(query)]
        if query and not rows:
            return {"models": [], "hint": f"модели {query} нет; завести её: looma_model_add с "
                                          f"repo {query} (имя модели будет адресом весов)"}
        return rows

    def looma_hf(self, action: str = "list", name: str = ""):
        if action == "forget":
            if not name:
                raise ops.OpError("forget: нужен name, аккаунт HuggingFace")
            return self.looma.hf_forget(name)
        doc = self.looma.hf_accounts()
        if action == "login":
            if not doc.get("enabled"):
                raise ops.OpError("вход через HuggingFace на площадке ещё не настроен")
            return {"login_url": doc.get("login_url"),
                    "hint": "адрес открывает человек в браузере, войдя в кабинет автора"}
        return {"accounts": doc.get("accounts") or [], "enabled": doc.get("enabled")}

    def looma_build(self, action: str = "list", ref: str = "", model: str = "", build: str = "",
                    engine: str = "", extensions: Optional[list] = None, summary: str = "",
                    cards: str = "", surcharge: Optional[dict] = None, own: bool = False,
                    name: str = ""):
        builds = self.looma.builds
        if action in ("", "list"):
            if model:
                found = self.looma.models(model)
                if not found:
                    raise ops.OpError(f"модели {model} в каталоге нет")
                return {"model": found[0]["id"], "builds": found[0].get("builds") or [],
                        "hint": "обычный вызов идёт на любую; закрепить одну: build в "
                                "looma_call или в шаге gpu:"}
            code = self.looma.engines.mine().get("layers") or []
            return {"builds": builds.list(), "code": code,
                    "hint": "builds: сборки площадки и авторов (движок с расширениями); code: "
                            "весь свой код (движки и расширения): версии, ревью, сборка "
                            "образа, начисления (looma_engine_submit)"}
        if action == "show":
            if not ref:
                raise ops.OpError("show: нужен ref, автор/сборка")
            return builds.get(ref)
        if action == "add":
            if not (ref or name) or not engine or not extensions:
                raise ops.OpError("add: ref (имя сборки), engine и extensions; движок без "
                                  "расширений уже сборка")
            return builds.add(ref or name, engine=engine, extensions=extensions,
                              summary=summary, cards=cards, surcharge=surcharge)
        if action == "set":
            if not ref:
                raise ops.OpError("set: нужен ref, автор/сборка")
            return builds.update(ref, summary=summary or None, cards=cards or None,
                                 surcharge=surcharge)
        if action == "attach":
            if not model or not build:
                raise ops.OpError("attach: model и build")
            made = builds.attach(model, build, own=own, name=name)
            if made.get("already"):
                return {**made, "note": ops.attached_lines(made, model, build)[0]}
            return {**made, "next": f"вызов на ней: looma_call model={model} "
                                    f"build={made.get('label') if own else build}"}
        if action == "detach":
            if not model or not build:
                raise ops.OpError("detach: model и build")
            for entry in self.looma.entries.list():
                names = {entry.get("label"), entry.get("name"), *(entry.get("aliases") or [])}
                for row in entry.get("builds") or []:
                    if (model in names and row.get("build") == build) or \
                            row.get("label") == build:
                        return builds.detach(row["id"])
            # Сборка модели площадки, которую присоединили вы: по имени.
            return builds.detach(model=model, build=build)
        raise ops.OpError(f"неизвестное действие {action}")

    def looma_model_list(self):
        doc = self.looma.entries.mine()
        return {"handle": doc.get("handle") or "",
                "models": [ops.entry_row(e) for e in doc["services"]]}

    def looma_model_check(self, repo: str = "", engine: str = "",
                          recipe: Optional[dict] = None, comfy: str = "", weights: str = ""):
        if comfy:
            found = self.looma.entries.check({**(recipe or {}), **ops.read_comfy(comfy)})
            return {k: found.get(k) for k in ("engine", "model", "weights", "fits", "nodes_fit",
                                              "error", "recipe")}
        if not repo and not weights and "/" not in engine:
            raise ops.OpError("что проверить? weights: автор/веса, repo: владелец/модель или "
                              "comfy: описание графа")
        found = self.looma.entries.check({**(recipe or {}), **({"repo": repo} if repo else {}),
                                          **({"weights": ops.weight_ref(self.looma, weights)}
                                             if weights else {}),
                                          **({"engine": engine} if engine else {})})
        return {k: found.get(k) for k in ("engine", "model", "weights", "fits", "stages",
                                          "nodes_fit", "error")}

    def looma_model_add(self, name: str = "", repo: str = "", engine: str = "",
                        recipe: Optional[dict] = None, base: str = "", adapter: str = "",
                        preset: Optional[dict] = None, summary: str = "", always: bool = False,
                        handle: str = "", own_nodes: bool = False, node: str = "",
                        comfy: str = "", weights: str = "", from_recipe: str = ""):
        payload = ops.entry_payload(name=name, repo=repo, engine=engine, recipe=recipe, base=base,
                                    adapter=adapter, preset=preset, summary=summary,
                                    always=always, own=own_nodes, node=node,
                                    comfy=ops.read_comfy(comfy) if comfy else None,
                                    weights=ops.weight_ref(self.looma, weights) if weights else "",
                                    from_recipe=ops.recipe_ref(self.looma, from_recipe)
                                    if from_recipe else "")
        return self._model(ops.add_entry(self.looma, payload, handle))

    def looma_engine_list(self):
        doc = self.looma.engines.mine()
        return {"handle": doc.get("handle") or "", "engines": doc["layers"],
                "moved": "списки движков и сборок теперь один: looma_build с action list "
                         "(свой код на ревью там же, поле code); этот инструмент уйдёт в "
                         "следующем выпуске kit"}

    def looma_engine_submit(self, directory: str = "", repo: str = "", commit: str = "",
                            path: str = "", extension: bool = False,
                            fee: Optional[dict] = None, own: bool = False, origin: str = ""):
        self._need_handle()
        if repo or commit:
            if directory:
                raise ops.OpError("либо directory (папка движка), либо repo и commit: "
                                  "вместе не нужно")
            if not repo or not commit:
                raise ops.OpError("из GitHub нужны оба: repo и commit (40 знаков)")
            return self.looma.engines.submit(repo=repo, commit=commit, path=path,
                                             kind="extension" if extension else "engine",
                                             fee=fee, own=own)
        if not directory:
            raise ops.OpError("какую папку подать? directory: папка с looma-engine.yaml")
        data, kind, files = ops.pack_engine(Path(directory))
        made = (self.looma.engines.try_archive(data, kind=kind) if own else
                self.looma.engines.submit_archive(data, kind=kind, fee=fee, origin=origin))
        return {**made, "files": len(files)}

    def looma_engine_code(self, engine: str, file: str = "", number: Optional[int] = None):
        if file:
            return self.looma.engines.code_file(engine, file, number=number)
        return self.looma.engines.code(engine, number=number)

    def _need_handle(self) -> None:
        if not self.looma.engines.mine().get("handle"):
            raise ops.OpError("сначала задайте имя автора: с него начинаются имена движков "
                              "(looma_model_add с handle или `looma model name <имя>`)")

    def looma_engine_try(self, directory: str):
        self._need_handle()
        data, kind, files = ops.pack_engine(Path(directory))
        made = self.looma.engines.try_archive(data, kind=kind)
        return {**made, "files": len(files),
                "next": (f"версия {made.get('submitted')} без ревью, только на своих узлах. "
                         f"Модель: looma_model_add с engine {made['ref']} (или looma_model_set "
                         f"с engine_version {made.get('submitted')}), затем looma_call")}

    def looma_node_list(self):
        doc = self.looma.nodes.mine()
        keep = ("node_id", "title", "online", "pending", "accepts_tasks", "refusal", "shared",
                "gpu_name", "device", "gpus_total", "gpus_free", "vram_free_gib",
                "agent_version", "accepts", "work", "engines", "accrued", "key_id")
        return {"nodes": [{k: n.get(k) for k in keep} for n in doc["nodes"]],
                "share": doc.get("share")}

    def looma_node_connect(self, label: str = ""):
        made = self.looma.nodes.connect(label)
        return {"node_id": made.get("node_id"), "command": made["command"],
                "note": "в команде ключ: он показывается один раз, в ответах его не повторяй. "
                        "Команду запускают на машине с видеокартой (драйвер NVIDIA, Docker, "
                        "NVIDIA Container Toolkit); через минуту узел виден в looma_node_list"}

    def _node(self, name: str) -> dict:
        node = self.looma.nodes.find(name)
        if node is None:
            raise ops.OpError(f"узла {name!r} у вас нет: looma_node_list покажет свои")
        return node

    def looma_node_rename(self, node: str, title: str):
        return self.looma.nodes.rename(self._node(node)["node_id"], title)

    def looma_node_disconnect(self, node: str, confirm: str):
        found = self._node(node)
        if confirm != found["node_id"]:
            raise ops.OpError(f"confirm должен повторять имя узла ({found['node_id']})")
        self.looma.nodes.disconnect(found["key_id"])
        return {"node_id": found["node_id"], "disconnected": True}

    def looma_call(self, model: str, text: str = "", image_prompt: str = "", path: str = "",
                   method: str = "POST", body=None, headers: Optional[dict] = None,
                   out: str = "", images: Optional[list] = None, input: Optional[dict] = None,
                   files: Optional[dict] = None, build: str = "",
                   **more):  # noqa: A002
        wait_not = bool(more.pop("async", False))
        pin = {"build": build} if build else {}
        if more:
            raise TypeError(f"лишние аргументы: {', '.join(sorted(more))}")
        if "@" in model and "/" in model.partition("@")[0]:
            return self._draft(model, text=text, image_prompt=image_prompt, input=input,
                               files=files, out=out, wait=not wait_not)
        if (wait_not or (input and not image_prompt)) and not path and body is None:
            # `async` у изображения или видео (рецепт-граф, модель): задание, как
            # `looma call --async` (ревью второго круга, п. 33). Граф со своим
            # API и полями входа зовут через /v1/run, как CLI.
            kind = ops.kind_of(self.looma, model)
            if kind == "api" and not image_prompt:
                # Без полей входа тело пустое, как у CLI (ревью третьего круга,
                # п. 20).
                path, body, input = "/", input if input else None, None
            elif kind in ("image", "video") and wait_not:
                from loomafloat.client import _data_url

                job = self.looma.job_create(kind, {
                    "model": model, "prompt": image_prompt or text or "",
                    **({"input": input} if input else {}),
                    # Исходные изображения правки идут в задание (п. 20).
                    **({"images": [_data_url(item) for item in images]}
                       if images and kind == "image" else {}),
                    **pin})
                return {"job": job.doc,
                        "next": f"looma_job id={job.id} wait=true out=<файл или папка>"}
        if input and not image_prompt:
            return {"model": model, "answer": self.looma.chat(model, input=input, **pin), **pin}
        if image_prompt:
            target = Path(out or "image.png")
            target.write_bytes(self.looma.image(model, image_prompt, images=images or None,
                                                **pin)[0])
            return {"model": model, "image": str(target.resolve()), **pin}
        if path or body is not None or wait_not:
            answer = self.looma.run(model, path or "/", method=method, body=body,
                                    headers=headers, wait=not wait_not, **pin)
            if hasattr(answer, "doc"):
                return {"job": answer.doc, "next": f"looma_job id={answer.id} wait=true"}
            result = {"status": answer.status, "headers": answer.headers}
            kind = answer.headers.get("content-type", "")
            if out:
                Path(out).write_bytes(answer.content)
                result["saved"] = str(Path(out).resolve())
            elif kind.startswith(("text/", "application/json")) or not kind:
                result["body"] = answer.text[:20000]
            else:
                result["body"] = f"{len(answer.content)} байт {kind}: сохраните через out"
            return result
        return {"model": model, "answer": self.looma.chat(model, text or "Привет!", **pin),
                **pin}

    def _draft(self, model: str, *, text: str = "", image_prompt: str = "",
               input: Optional[dict] = None, files: Optional[dict] = None, out: str = "",
               wait: bool = True) -> dict:  # noqa: A002
        """Черновик рецепта: настройка — как модель, поля движка и граф — заданием."""
        doc = self.looma.recipes.get(model.partition("@")[0])
        if doc.get("kind") == "preset":
            base_kind = doc.get("base_kind") or "text"
            if base_kind == "image" or image_prompt:
                target = Path(out or "image.png")
                target.write_bytes(self.looma.image(model, image_prompt or text,
                                                    **({"input": input} if input else {}))[0])
                return {"model": model, "image": str(target.resolve())}
            if base_kind == "video":
                job = self.looma.video(model, text, wait=True, **({"input": input} if input
                                                                  else {}))
                target = Path(out or "video.mp4")
                target.write_bytes(job.content())
                return {"model": model, "video": str(target.resolve())}
            answer = self.looma.chat(model, input=input) if input and not text else \
                self.looma.chat(model, text or "Привет!")
            return {"model": model, "answer": answer}
        uploaded = {name: self.looma.upload(Path(path))["id"]
                    for name, path in (files or {}).items()}
        job = self.looma.recipes.call(model, inputs=input if doc.get("kind") != "graph" else None,
                                      files=uploaded or None, wait=wait)
        result = {"job": job.doc}
        if not wait:
            result["next"] = f"looma_job id={job.id} wait=true"
            return result
        done = job.doc.get("result") or {}
        if job.status == "succeeded" and done.get("outputs"):
            result["saved"] = [str(p) for p in job.save_outputs(Path(out or f"recipe-{job.id[-8:]}"))]
        elif job.status == "succeeded" and done.get("url"):
            if out:
                Path(out).write_bytes(job.content())
                result["saved"] = str(Path(out).resolve())
            else:
                result["body"] = job.content()[:20000].decode("utf-8", "replace")
        return result

    def looma_job(self, id: str, wait: bool = False, timeout_s: float = 600.0, out: str = "",
                  cancel: bool = False):
        job = self.looma.job(id)
        if cancel:
            return job.cancel().doc
        if wait or out:
            try:
                job.wait(poll_s=5.0, timeout_s=timeout_s)
            except LoomaError as exc:
                if "не готово" in exc.message:
                    return {**job.doc, "note": f"ещё идёт; спросите позже: {exc.message}"}
                raise
        doc = dict(job.doc)
        result = doc.get("result") or {}
        if out and result.get("outputs"):
            # Выходы графа и движка файлами в папку, как CLI (ревью третьего
            # круга, п. 20); папки нет — заводится.
            doc["saved"] = [str(path.resolve()) for path in job.save_outputs(Path(out))]
        elif out and result.get("url"):
            data = job.content()
            target = ops.out_path(out, job.id, data, result.get("content_type") or "")
            target.write_bytes(data)
            doc["saved"] = str(target.resolve())
        return doc

    def looma_income(self, period: str = "month"):
        return self.looma.income(period)

    def looma_engine_share(self, name: str, public: bool):
        layer = ops.find_layer(self.looma, name)
        return self.looma.engines.share(layer["ref"], bool(public))

    def looma_model_set(self, name: str, summary: Optional[str] = None,
                        price: Optional[dict] = None, preset: Optional[dict] = None,
                        always: Optional[bool] = None, own_nodes: Optional[bool] = None,
                        engine_version=None, fields: Optional[dict] = None,
                        node: Optional[str] = None, comfy: str = "", weights_version=None):
        if preset is not None:
            raise ops.OpError("настройку правят у рецепта: looma_recipe add с тем же name, base и "
                              "новым preset даёт версию")
        entry = ops.find_entry(self.looma, name)
        changes = {k: v for k, v in (("summary", summary), ("price", price),
                                     ("engine_version", engine_version), ("fields", fields),
                                     ("own_node", node), ("weights_version", weights_version))
                   if v is not None}
        if always is not None:
            changes.update({"min_replicas": 1, "max_replicas": max(1, entry["max_replicas"])}
                           if always else {"min_replicas": 0})
        if own_nodes is not None:
            changes["contours"] = ["own"] if own_nodes else None
        if comfy:
            found = ops.read_comfy(comfy)
            changes.update(description=found["description"], graph=found["graph"])
        if not changes:
            raise ops.OpError("что поменять? summary, price, always, own_nodes, node, fields, "
                              "engine_version или comfy")
        return self._model(self.looma.entries.update(entry["id"], changes))

    def looma_comfy_sets(self):
        return {"extensions": self.looma.comfy.extensions()}

    def looma_comfy_inspect(self, graph: str, write: str = ""):
        if write and Path(write).exists():
            raise ops.OpError(f"{write} уже есть: черновик не перезаписывает файл")
        parsed, source = ops.graph_source(self.looma, graph, write)
        report = self.looma.comfy.inspect(parsed)
        if write:
            target = Path(write)
            graph_file = os.path.relpath(source.resolve(), target.resolve().parent)
            target.write_text(ops.comfy_yaml(report, graph_file), encoding="utf-8")
            report = {**report, "written": str(target)}
        return report

    def looma_comfy_run(self, graph: str, weights: str = "", files: Optional[dict] = None,
                        out: str = "", wait: bool = True):
        return self.looma_run(engine=ops.COMFY_ENGINE, graph=graph, weights=weights,
                              files=files, out=out, wait=wait)

    def looma_comfy_editor(self, open: bool = True):  # noqa: A002 — имя поля
        made = self.looma.comfy.editor()
        opened = False
        if open:
            import webbrowser

            try:
                opened = webbrowser.open(made["url"])
            except Exception:                        # noqa: BLE001 — браузера может не быть
                opened = False
        return {"url": made["url"], "opened": opened,
                "how": "вход учётной записью витрины Looma Float; в первый раз редактор "
                       "попросит согласие на доступ к каталогу (отозвать: витрина, «Доступы "
                       "сервисов»)"}

    def looma_comfy_runs(self, id: str = "", cancel: bool = False):  # noqa: A002 — имя поля
        if cancel:
            if not id:
                raise ops.OpError("какое задание снять? id")
            return self.looma.job(id).cancel().doc
        if id:
            return self.looma.job(id).doc
        return {"runs": [doc for doc in self.looma.computes(limit=50)
                         if ops.is_comfy((doc.get("detail") or {}).get("engine"))]}

    def looma_run(self, engine: str = "", recipe: Optional[dict] = None, recipe_ref: str = "",
                  inputs: Optional[dict] = None, files: Optional[dict] = None,
                  wait: bool = True, graph: str = "", weights: str = "", out: str = ""):
        if not engine:
            return {"runs": self.looma.computes()}
        if ops.is_comfy(engine):
            return self._comfy_compute(graph, weights, recipe_ref, files or {}, out, wait)
        attached = ops.upload_files(self.looma, [f"{k}={v}" for k, v in (files or {}).items()])
        job = self.looma.compute(engine, recipe=recipe,
                                 recipe_ref=ops.recipe_ref(self.looma, recipe_ref)
                                 if recipe_ref else "", inputs=inputs, files=attached,
                                 wait=False)
        if not wait:
            return job.doc
        try:
            job.wait(poll_s=2.0, timeout_s=900.0)
        except LoomaError:
            pass
        out = dict(job.doc)
        if (out.get("result") or {}).get("url"):
            data = job.content()
            try:
                out["content"] = json.loads(data)
            except ValueError:
                out["content"] = data[:4000].decode("utf-8", "replace")
        return out

    def _comfy_compute(self, graph: str, weights: str, recipe_ref: str, files: dict, out: str,
                       wait: bool):
        """Граф ComfyUI общим механизмом: входные файлы — через /v1/files,
        файлы результата — в папку."""
        if bool(graph) == bool(recipe_ref):
            raise ops.OpError("какой граф позвать? graph: путь к графу или описанию, либо "
                              "recipe_ref: рецепт-граф")
        recipe, ref = None, ""
        if graph:
            recipe, source = ops.comfy_run_recipe(graph, weights)
            recipe["graph"], paths = ops.comfy_inputs(recipe["graph"],
                                                      source.resolve().parent, files)
        else:
            ref = ops.recipe_ref(self.looma, recipe_ref)
            paths = {name: Path(path) for name, path in files.items()}
        attached = {name: self.looma.upload(path)["id"] for name, path in paths.items()}
        job = self.looma.compute(ops.COMFY_ENGINE, recipe=recipe, recipe_ref=ref,
                                 files=attached, wait=False)
        if not wait:
            return {**job.doc, "files_sent": sorted(attached)}
        try:
            job.wait(poll_s=2.0, timeout_s=3000.0)
        except LoomaError:
            pass
        done = {**job.doc, "files_sent": sorted(attached)}
        if job.status == "succeeded":
            saved = job.save_outputs(Path(out or f"comfy-{job.id[-8:]}"))
            done["saved"] = [str(path) for path in saved]
            try:
                done["ui"] = json.loads(job.content()).get("ui") or {}
            except (LoomaError, ValueError, AttributeError):
                pass
        return done

    def looma_recipe(self, action: str = "list", ref: str = "", name: str = "", base: str = "",
                     preset: Optional[dict] = None, engine: str = "", build: str = "",
                     fields: Optional[dict] = None, summary: str = "", weights: str = "",
                     repo: str = "", graph: str = "", description: str = "",
                     price: Optional[dict] = None, text: str = "",
                     input: Optional[dict] = None, files: Optional[dict] = None,  # noqa: A002
                     out: str = "", own: bool = False, force: bool = False):
        if action in ("", "list"):
            return self.looma.recipes.view()
        if action == "try" and not (base or engine or graph):
            if not ref and not name:
                raise ops.OpError("try: нужен ref (вызов свежей версии) или name с base, engine "
                                  "или graph")
            full = ops.recipe_ref(self.looma, ref or name)
            draft = full if "@" in full else f"{full}@черновик"
            return self._draft(draft, text=text, input=input, files=files, out=out)
        if action in ("add", "try"):
            if not (name or ref):
                raise ops.OpError(f"{action}: нужен name")
            found, described = None, ""
            if graph:
                if graph.endswith((".yaml", ".yml")):
                    read = ops.read_comfy(graph)
                    found, described = read["graph"], read["description"]
                else:
                    found = ops.read_graph(graph)
            made = self.looma.recipes.add(name or ref, base=base, preset=preset, engine=engine,
                                          fields=fields, summary=summary, graph=found,
                                          description=described, price=price,
                                          build=build if base or found is not None else "",
                                          own=own and found is not None,
                                          trial=action == "try")
            if action == "try":
                draft = f"{made['ref']}@{made['version']}"
                return {"recipe": made["ref"], "version": made["version"], "draft": draft,
                        **self._draft(draft, text=text, input=input, files=files, out=out)}
            return made
        if not ref:
            raise ops.OpError(f"{action}: нужен ref")
        full = ops.recipe_ref(self.looma, ref)
        if action == "show":
            return self.looma.recipes.get(full)
        if action == "copy":
            return self.looma.recipes.copy(full, name)
        if action == "set":
            if price is None and not summary:
                raise ops.OpError("set: price или summary")
            return self.looma.recipes.update(full, summary=summary or None, price=price)
        if action == "model":
            if self.looma.recipes.get(full).get("kind") == "graph":
                raise ops.OpError(
                    f"граф ComfyUI моделью не делают: его зовут по имени, как модель (model: "
                    f"{full.partition('@')[0]}), считают общие реплики ComfyUI площадки. Цена за "
                    "вызов: action set с price {price_call: копейки}; для всех: action publish "
                    "(по слову автора). На своих узлах или своей сборке: action add с graph, "
                    "build и own")
            if not name:
                raise ops.OpError("model: нужен name, имя модели")
            more = {**({"summary": summary} if summary else {}),
                    **({"weights": ops.weight_ref(self.looma, weights)} if weights else {}),
                    **({"repo": repo} if repo else {}),
                    **({"description": ops.read_comfy_text(description), "engine": "comfyui"}
                       if description else {})}
            return self._model(ops.add_entry(self.looma, {"name": name, "recipe": full, **more}))
        if action == "publish":
            return self.looma.recipes.publish(full)
        if action == "unpublish":
            return self.looma.recipes.unpublish(full)
        if action == "open":
            return self.looma.recipes.open(full)
        if action == "close":
            return self.looma.recipes.close(full)
        if action == "remove":
            return self.looma.recipes.remove(full, force=bool(force))
        raise ops.OpError(f"action {action!r}: бывает list, show, add, try, set, copy, model, "
                          "publish, unpublish, open, close, remove")

    def looma_access(self, action: str = "list", id: Optional[int] = None):  # noqa: A002
        if action in ("", "list"):
            return {"data": self.looma.access.list()}
        if action == "revoke":
            if id is None:
                raise ops.OpError("revoke: нужен id, номер доступа из списка")
            return self.looma.access.revoke(int(id))
        raise ops.OpError(f"action {action!r}: бывает list и revoke")

    def looma_weights(self, action: str = "list", ref: str = "", name: str = "",
                      summary: str = "", revision: str = "", folder: str = "",
                      open: bool = False):  # noqa: A002 — имя поля из схемы инструмента
        if action in ("", "list"):
            return self.looma.weights.view()
        if not ref:
            raise ops.OpError(f"{action}: нужен ref")
        if action == "add":
            return self.looma.weights.add(ref, name=name, summary=summary, revision=revision,
                                          folder=folder, public=open)
        full = ops.weight_ref(self.looma, ref)
        if action == "show":
            return self.looma.weights.get(full)
        if action in ("open", "close"):
            return self.looma.weights.update(full, {"open": action == "open"})
        if action == "remove":
            return self.looma.weights.remove(full)
        raise ops.OpError(f"action {action!r}: бывает list, add, show, open, close, remove")

    def looma_comfy_weights(self, action: str = "list", ref: str = "", folder: str = "",
                            revision: str = ""):
        if action in ("", "list"):
            return self.looma.comfy.weights()
        if action == "add":
            if not ref or not folder:
                raise ops.OpError("add: нужны ref (владелец/репозиторий/путь) и folder "
                                  "(checkpoints, loras, vae…)")
            return self.looma.comfy.add_weight(ref, folder, revision=revision)
        if action == "remove":
            if not ref:
                raise ops.OpError("remove: нужен ref, запись автор/веса или имя файла")
            return self.looma.comfy.remove_weight(ref)
        raise ops.OpError(f"action {action!r}: бывает list, add, remove")

    def looma_model_logs(self, name: str, tail: int = 200):
        entry = ops.find_entry(self.looma, name)
        return self.looma.entries.logs(entry["id"], tail=tail)

    def looma_model_publish(self, name: str):
        entry = ops.find_entry(self.looma, name)
        return self._model(self.looma.entries.publish(entry["id"]))

    def looma_model_unpublish(self, name: str):
        entry = ops.find_entry(self.looma, name)
        return self._model(self.looma.entries.unpublish(entry["id"]))

    def looma_model_delete(self, name: str, confirm: str):
        entry = ops.find_entry(self.looma, name)
        if confirm != entry["label"]:
            raise ops.OpError(f"confirm должен повторять имя модели ({entry['label']}): "
                              "удаление необратимо")
        gone = self.looma.entries.delete(entry["id"])
        return {"name": entry["label"], "deleted": True,
                "dependents": gone.get("dependents", 0)}

    @staticmethod
    def _model(entry: dict) -> dict:
        row = ops.entry_row(entry)
        if entry.get("form") == "light":
            row["preset"] = entry.get("preset") or {}
        return row

    def looma_deploy(self, directory: str, app: Optional[str] = None, promote: bool = False):
        return ops.deploy(self.looma, Path(directory), app=app, promote=promote,
                          on_progress=self._progress)

    def looma_releases(self, app: str):
        return [{k: r.get(k) for k in ("number", "status", "error", "created_at")}
                for r in self.looma.apps.releases(app)]

    def looma_logs(self, app: str, process: Optional[str] = None, environment: str = "prod",
                   tail: int = 100):
        if not process:
            names = [p["process"] for p in self.looma.apps.processes(app, environment)]
            if not names:
                return (f"на {environment} нет запущенных процессов: веб мог заснуть, "
                        "looma_check разбудит его")
            process = "web" if "web" in names else names[0]
        return self.looma.apps.logs(app, process, environment=environment,
                                    tail=max(1, min(int(tail), 2000)))

    def looma_check(self, app: str, environment: str = "staging", path: str = "/",
                    public: bool = False):
        if public:
            return ops.check(ops.app_url(self.looma, app, environment), path=path)
        return ops.check_app(self.looma, app, environment, path)

    def looma_promote(self, app: str, release: Optional[int] = None):
        doc = self.looma.apps.promote(app, release)
        return {"prod_release": doc.get("prod_release"), "prod_url": (doc.get("urls") or {})
                .get("prod"), "next": "проверь prod: looma_check с environment=prod"}

    def looma_rollback(self, app: str, environment: str = "prod"):
        doc = self.looma.apps.rollback(app, environment)
        return {f"{environment}_release": doc.get(f"{environment}_release"),
                "next": f"проверь {environment}: looma_check"}

    def looma_stop(self, app: str, environment: Optional[str] = None):
        doc = self.looma.apps.stop(app, environment)
        return {"staging_release": doc.get("staging_release"),
                "prod_release": doc.get("prod_release")}

    def looma_restart(self, app: str, process: str, environment: str = "prod"):
        try:
            return self.looma.apps.restart(app, process, environment)
        except LoomaError as exc:
            if exc.status == 404 and process == "web":
                return "web спит: проснётся первым запросом (looma_check), уже с новыми секретами"
            raise

    def looma_secrets_list(self, app: str):
        return [row["name"] for row in self.looma.apps.secrets(app)]

    def looma_secrets_set(self, app: str, values: dict):
        if not isinstance(values, dict) or not values:
            raise ops.OpError("values: {ИМЯ: значение}")
        rows = self.looma.apps.set_secrets(app, values)
        return {"secrets": [row["name"] for row in rows],
                "next": "процессы увидят новые значения после looma_restart"}

    def looma_stats(self, app: str, days: int = 30):
        doc = self.looma.apps.stats(app, days=max(1, min(int(days), 90)))
        return {k: doc[k] for k in ("app", "days", "totals", "channels", "events", "models",
                                    "top_clients")}

    def looma_publish(self, app: str):
        state = ops.listing_state(self.looma.apps.publish(app))
        state["next"] = "ответ модератора: looma_listing"
        return state

    def looma_listing(self, app: str):
        return ops.listing_state(self.looma.apps.listing(app))

    def looma_unpublish(self, app: str):
        return ops.listing_state(self.looma.apps.unpublish(app))

    def looma_destroy(self, app: str, confirm: str):
        if confirm != app:
            raise ops.OpError("confirm должен повторять имя сервиса: удаление необратимо")
        self.looma.apps.delete(app)
        return f"сервис {app} удалён вместе с базой, бакетом и релизами"


def serve(stdin=None, stdout=None, looma: Optional[Looma] = None) -> None:
    server = Server(looma, stdout)
    for line in stdin or sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            server.send({"jsonrpc": "2.0", "id": None,
                         "error": {"code": -32700, "message": "не JSON"}})
            continue
        batch = message if isinstance(message, list) else [message]
        for item in batch:
            answer = server.handle(item) if isinstance(item, dict) else None
            if answer is not None:
                server.send(answer)


__all__ = ["INSTRUCTIONS", "Server", "TOOLS", "serve"]
